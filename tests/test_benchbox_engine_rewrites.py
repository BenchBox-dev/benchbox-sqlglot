import unittest

import sqlglot
from sqlglot import exp, parse_one
from sqlglot.benchbox.engine_rewrites import (
    add_derived_table_aliases,
    add_query_settings,
    arg_extremes_to_array_agg,
    cast_compared_columns,
    cast_union_null_columns,
    clickhouse_statement_timestamp,
    correlated_exists_to_in,
    create_or_replace_table_to_drop_create,
    decimal_zero_literals,
    distinct_driver_to_derived_table,
    exact_decimal_quotients,
    expand_star_exclude,
    ignore_nulls_to_array_agg,
    lowercase_identifiers,
    null_for_single_row_sample_aggregates,
    qualify_order_by_columns,
    questdb_decimal_aggregates,
    questdb_decimal_assignments,
    questdb_decimal_division,
    questdb_decimal_in_filters,
    range_windows_to_self_join,
    year_window_extremes_to_month_joins,
    regexp_extract_to_regexp_match,
    try_cast_to_input_check,
    type_placeholders,
    wide_date_types,
)
from sqlglot.benchbox.rewrites import safe_division

UPPERCASE_NAMES = (r"[A-Z][A-Z_]+_SK", r"[A-Z][A-Z_]+_AMT", "D_YEAR", "D_MOY")


def clickhouse(sql, func, *args, **kwargs):
    return func(parse_one(sql, read="clickhouse"), *args, **kwargs).sql("clickhouse")


class TestLowercaseIdentifiers(unittest.TestCase):
    def test_matching_identifiers_are_lowercased(self):
        self.assertEqual(
            clickhouse(
                "SELECT SR_RETURN_AMT, t.D_YEAR AS D_MOY FROM t WHERE SS_ITEM_SK = 1",
                lowercase_identifiers,
                UPPERCASE_NAMES,
            ),
            "SELECT sr_return_amt, t.d_year AS d_moy FROM t WHERE ss_item_sk = 1",
        )

    def test_literals_functions_and_other_names_are_untouched(self):
        sql = "SELECT 'D_YEAR', COUNT(XY_SK), Mixed_Case_SK, OTHER_NAME FROM T"
        self.assertEqual(
            clickhouse(sql, lowercase_identifiers, UPPERCASE_NAMES),
            "SELECT 'D_YEAR', COUNT(xy_sk), Mixed_Case_SK, OTHER_NAME FROM T",
        )

    def test_quoted_identifier_is_lowercased_and_stays_quoted(self):
        self.assertEqual(
            clickhouse('SELECT "D_YEAR" FROM t', lowercase_identifiers, UPPERCASE_NAMES),
            'SELECT "d_year" FROM t',
        )

    def test_compiled_patterns_and_no_patterns(self):
        import re

        sql = "SELECT D_YEAR FROM t"
        self.assertEqual(
            clickhouse(sql, lowercase_identifiers, [re.compile("D_YEAR")]), "SELECT d_year FROM t"
        )
        self.assertEqual(clickhouse(sql, lowercase_identifiers, []), sql)

    def test_copy_flag(self):
        tree = parse_one("SELECT D_YEAR FROM t", read="clickhouse")
        lowercase_identifiers(tree, ["D_YEAR"])
        self.assertEqual(tree.sql("clickhouse"), "SELECT D_YEAR FROM t")
        lowercase_identifiers(tree, ["D_YEAR"], copy=False)
        self.assertEqual(tree.sql("clickhouse"), "SELECT d_year FROM t")


class TestDecimalZeroLiterals(unittest.TestCase):
    def test_coalesce_arithmetic_and_case_results(self):
        self.assertEqual(
            clickhouse(
                "SELECT COALESCE(x, 0.0), y - 0.00, 0.0 + z, CASE WHEN a > 1 THEN 0.0 ELSE 0.0 END, IF(a, 0.0, b) FROM t",
                decimal_zero_literals,
            ),
            "SELECT COALESCE(x, CAST(0 AS Decimal(15, 2))), y - CAST(0 AS Decimal(15, 2)), "
            "CAST(0 AS Decimal(15, 2)) + z, CASE WHEN a > 1 THEN CAST(0 AS Decimal(15, 2)) "
            "ELSE CAST(0 AS Decimal(15, 2)) END, CASE WHEN a THEN CAST(0 AS Decimal(15, 2)) ELSE b END FROM t",
        )

    def test_other_literals_are_untouched(self):
        sql = "SELECT COALESCE(x, 0), y - 0.05, z * 1.0, 0.0, f(0.0), (1 + 0.0) FROM t"
        self.assertEqual(clickhouse(sql, decimal_zero_literals), sql)

    def test_precision_and_scale(self):
        self.assertEqual(
            clickhouse("SELECT COALESCE(x, 0.0) FROM t", decimal_zero_literals, 7, 3),
            "SELECT COALESCE(x, CAST(0 AS Decimal(7, 3))) FROM t",
        )

    def test_other_dialects_write_their_own_decimal(self):
        tree = decimal_zero_literals(parse_one("SELECT COALESCE(x, 0.0) FROM t"))
        self.assertEqual(tree.sql("duckdb"), "SELECT COALESCE(x, CAST(0 AS DECIMAL(15, 2))) FROM t")


class TestClickHouseTransformComposition(unittest.TestCase):
    def test_division_by_a_decimal_cast_and_by_zero_literals(self):
        tree = parse_one(
            "SELECT a / b, a / 2, 1 / CAST(c AS Nullable(Decimal(7, 2))), a / NULLIF(d, 0), a / 0.0 FROM t",
            read="clickhouse",
        )
        tree = safe_division(decimal_zero_literals(tree), "clickhouse")
        self.assertEqual(
            tree.sql("clickhouse"),
            "SELECT a / nullIf(b, 0), a / 2, 1 / nullIf(CAST(c AS Nullable(Decimal(7, 2))), 0), "
            "a / nullIf(d, 0), a / nullIf(CAST(0 AS Decimal(15, 2)), 0) FROM t",
        )


class TestAddQuerySettings(unittest.TestCase):
    def test_select_and_with(self):
        for sql in ("SELECT 1", "WITH c AS (SELECT 1) SELECT * FROM c"):
            with self.subTest(sql=sql):
                self.assertEqual(
                    clickhouse(sql, add_query_settings, {"joined_subquery_requires_alias": 0}),
                    sql + " SETTINGS joined_subquery_requires_alias = 0"
                    if sql == "SELECT 1"
                    else "WITH c AS (SELECT 1) SELECT * FROM c SETTINGS joined_subquery_requires_alias = 0",
                )

    def test_values_are_literals(self):
        self.assertEqual(
            clickhouse(
                "SELECT 1",
                add_query_settings,
                {
                    "join_algorithm": "grace_hash",
                    "grace_hash_join_initial_buckets": 8,
                    "flag": True,
                    "ratio": 0.5,
                },
            ),
            "SELECT 1 SETTINGS join_algorithm = 'grace_hash', grace_hash_join_initial_buckets = 8, flag = 1, ratio = 0.5",
        )

    def test_string_value_escapes_quotes(self):
        self.assertEqual(
            clickhouse("SELECT 1", add_query_settings, {"name": "it's"}),
            "SELECT 1 SETTINGS name = 'it''s'",
        )

    def test_existing_setting_is_replaced_and_others_kept(self):
        self.assertEqual(
            clickhouse("SELECT 1 SETTINGS a = 1, b = 2", add_query_settings, {"A": 3}),
            "SELECT 1 SETTINGS b = 2, A = 3",
        )

    def test_set_operation_settings_go_on_the_last_select(self):
        self.assertEqual(
            clickhouse("SELECT 1 UNION ALL SELECT 2", add_query_settings, {"a": 1}),
            "SELECT 1 UNION ALL SELECT 2 SETTINGS a = 1",
        )

    def test_non_query_and_empty_settings_are_unchanged(self):
        self.assertEqual(
            clickhouse("DROP TABLE t", add_query_settings, {"a": 1}),
            "DROP TABLE t",
        )
        self.assertEqual(clickhouse("SELECT 1", add_query_settings, {}), "SELECT 1")


Q10_SHAPE = (
    "SELECT c.c_customer_sk FROM customer AS c, customer_address AS ca "
    "WHERE c.c_current_addr_sk = ca.ca_address_sk "
    "AND EXISTS(SELECT * FROM store_sales, date_dim WHERE c.c_customer_sk = ss_customer_sk "
    "AND ss_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3) "
    "AND (EXISTS(SELECT * FROM web_sales, date_dim WHERE c.c_customer_sk = ws_bill_customer_sk "
    "AND ws_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3) "
    "OR EXISTS(SELECT * FROM catalog_sales, date_dim WHERE c.c_customer_sk = cs_ship_customer_sk "
    "AND cs_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3))"
)


class TestCorrelatedExistsToIn(unittest.TestCase):
    def rewrite(self, sql, **kwargs):
        return correlated_exists_to_in(parse_one(sql, read="clickhouse"), **kwargs).sql(
            "clickhouse"
        )

    def test_three_semi_joins_under_and_or(self):
        self.assertEqual(
            self.rewrite(Q10_SHAPE, expected=3),
            "SELECT c.c_customer_sk FROM customer AS c CROSS JOIN customer_address AS ca "
            "WHERE c.c_current_addr_sk = ca.ca_address_sk "
            "AND c.c_customer_sk IN (SELECT ss_customer_sk FROM store_sales CROSS JOIN date_dim "
            "WHERE ss_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3) "
            "AND (c.c_customer_sk IN (SELECT ws_bill_customer_sk FROM web_sales CROSS JOIN date_dim "
            "WHERE ws_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3) "
            "OR c.c_customer_sk IN (SELECT cs_ship_customer_sk FROM catalog_sales CROSS JOIN date_dim "
            "WHERE cs_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3))",
        )

    def test_unexpected_count_fails_closed(self):
        for expected in (0, 2, 4):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                self.rewrite(Q10_SHAPE, expected=expected)
        with self.assertRaises(ValueError):
            self.rewrite("SELECT 1 FROM c WHERE c.a = 1", expected=1)

    def test_correlated_equality_on_either_side_and_sole_predicate(self):
        self.assertEqual(
            self.rewrite("SELECT 1 FROM c WHERE EXISTS(SELECT 1 FROM s WHERE s.k = c.k)"),
            "SELECT 1 FROM c WHERE c.k IN (SELECT s.k FROM s)",
        )

    def test_not_exists_is_left_alone(self):
        sql = "SELECT 1 FROM c WHERE NOT EXISTS(SELECT 1 FROM s WHERE s.k = c.k)"
        self.assertEqual(self.rewrite(sql), sql)
        sql = "SELECT 1 FROM c WHERE NOT (EXISTS(SELECT 1 FROM s WHERE s.k = c.k) OR c.a = 1)"
        self.assertEqual(self.rewrite(sql), sql)

    def test_exists_outside_where_is_left_alone(self):
        sql = "SELECT EXISTS(SELECT 1 FROM s WHERE s.k = c.k) FROM c"
        self.assertEqual(self.rewrite(sql), sql)

    def test_unsupported_inner_shapes_are_left_alone(self):
        for inner in (
            "SELECT 1 FROM s WHERE s.k = c.k AND s.v > c.v",
            "SELECT 1 FROM s WHERE s.k > c.k",
            "SELECT 1 FROM s WHERE s.k = c.k GROUP BY s.k",
            "SELECT 1 FROM s WHERE s.k = c.k LIMIT 1",
            "SELECT DISTINCT 1 FROM s WHERE s.k = c.k",
            "SELECT 1 FROM s WHERE s.k = c.k AND s.v > (SELECT AVG(v) FROM s)",
            "SELECT 1 FROM s WHERE c.k = c.j",
            "SELECT 1 FROM s",
        ):
            with self.subTest(inner=inner):
                sql = f"SELECT 1 FROM c WHERE EXISTS({inner})"
                self.assertEqual(self.rewrite(sql), sql)

    def test_uncorrelated_exists_is_left_alone(self):
        sql = "SELECT 1 FROM c WHERE EXISTS(SELECT 1 FROM s WHERE s.v = 1)"
        self.assertEqual(self.rewrite(sql), sql)

    def test_copy_flag(self):
        tree = parse_one("SELECT 1 FROM c WHERE EXISTS(SELECT 1 FROM s WHERE s.k = c.k)")
        correlated_exists_to_in(tree)
        self.assertIn("EXISTS", tree.sql())
        correlated_exists_to_in(tree, copy=False)
        self.assertNotIn("EXISTS", tree.sql())


class TestAddDerivedTableAliases(unittest.TestCase):
    def alias(self, sql, **kwargs):
        return add_derived_table_aliases(parse_one(sql, read="starrocks"), **kwargs).sql(
            "starrocks"
        )

    def test_from_subquery_gets_alias(self):
        self.assertEqual(
            self.alias("SELECT * FROM (SELECT 1 AS x)"), "SELECT * FROM (SELECT 1 AS x) AS `_sq0`"
        )

    def test_existing_aliases_are_respected(self):
        for sql in (
            "SELECT * FROM (SELECT 1 AS x) AS sq",
            "SELECT * FROM (SELECT 1 AS x) sq",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(self.alias(sql), "SELECT * FROM (SELECT 1 AS x) AS sq")

    def test_in_and_scalar_subqueries_are_not_aliased(self):
        sql = "SELECT (SELECT 1) FROM t WHERE id IN (SELECT id FROM s) AND EXISTS(SELECT 1)"
        self.assertEqual(self.alias(sql), sql)

    def test_comma_and_explicit_joins_with_distinct_aliases(self):
        self.assertEqual(
            self.alias(
                "SELECT * FROM t1, (SELECT id FROM t2), (SELECT 2) JOIN (SELECT 3) ON 1 = 1"
            ),
            "SELECT * FROM t1, (SELECT id FROM t2) AS `_sq0`, (SELECT 2) AS `_sq1` "
            "JOIN (SELECT 3) AS `_sq2` ON 1 = 1",
        )

    def test_cte_body_and_with_inside_subquery(self):
        self.assertEqual(
            self.alias("SELECT * FROM (WITH cte AS (SELECT 1) SELECT * FROM cte)"),
            "SELECT * FROM (WITH cte AS (SELECT 1) SELECT * FROM cte) AS `_sq0`",
        )
        self.assertEqual(
            self.alias("WITH c AS (SELECT * FROM (SELECT 1)) SELECT * FROM c"),
            "WITH c AS (SELECT * FROM (SELECT 1) AS `_sq0`) SELECT * FROM c",
        )

    def test_union_after_subquery_and_nested_subqueries(self):
        self.assertEqual(
            self.alias("SELECT * FROM (SELECT 1) UNION SELECT 2"),
            "SELECT * FROM (SELECT 1) AS `_sq0` UNION SELECT 2",
        )
        self.assertEqual(
            self.alias("SELECT * FROM (SELECT * FROM (SELECT 2))"),
            "SELECT * FROM (SELECT * FROM (SELECT 2) AS `_sq1`) AS `_sq0`",
        )

    def test_prefix_and_quoting(self):
        self.assertEqual(
            self.alias("SELECT * FROM (SELECT 1)", prefix="dt", quoted=False),
            "SELECT * FROM (SELECT 1) AS dt0",
        )

    def test_copy_flag(self):
        tree = parse_one("SELECT * FROM (SELECT 1)")
        add_derived_table_aliases(tree)
        self.assertEqual(tree.sql(), "SELECT * FROM (SELECT 1)")
        add_derived_table_aliases(tree, copy=False)
        self.assertEqual(tree.sql(), 'SELECT * FROM (SELECT 1) AS "_sq0"')


class TestQualifyOrderByColumns(unittest.TestCase):
    CTES = (
        "WITH ss_items AS (SELECT 1 AS item_id), cs_items AS (SELECT 1 AS item_id), "
        "ws_items AS (SELECT 1 AS item_id) "
    )

    def qualify(self, sql, qualifiers=None):
        if qualifiers is None:
            qualifiers = {"item_id": "ss_items"}
        return qualify_order_by_columns(parse_one(sql), qualifiers).sql()

    def test_unqualified_and_quoted_order_by_columns(self):
        body = "SELECT ss_items.item_id FROM ss_items, cs_items, ws_items ORDER BY {}, item_rev"
        self.assertEqual(
            self.qualify(self.CTES + body.format("item_id")),
            self.CTES + body.format("ss_items.item_id"),
        )
        self.assertEqual(
            self.qualify(self.CTES + body.format('"item_id"')),
            self.CTES + body.format('"ss_items"."item_id"'),
        )

    def test_qualified_reference_and_other_columns_are_untouched(self):
        sql = self.CTES + "SELECT 1 FROM ss_items, cs_items ORDER BY cs_items.item_id, other"
        self.assertEqual(self.qualify(sql), sql)

    def test_select_without_the_source_is_untouched(self):
        sql = "SELECT item_id FROM cs_items ORDER BY item_id"
        self.assertEqual(self.qualify(sql), sql)

    def test_alias_that_redefines_the_name_is_untouched(self):
        sql = "SELECT a + b AS item_id FROM ss_items ORDER BY item_id"
        self.assertEqual(self.qualify(sql), sql)
        self.assertEqual(
            self.qualify("SELECT ss_items.item_id AS item_id FROM ss_items ORDER BY item_id"),
            "SELECT ss_items.item_id AS item_id FROM ss_items ORDER BY ss_items.item_id",
        )

    def test_source_alias_and_case_insensitivity(self):
        self.assertEqual(
            self.qualify("SELECT 1 FROM t AS Ss_Items ORDER BY ITEM_ID", {"item_id": "ss_items"}),
            "SELECT 1 FROM t AS Ss_Items ORDER BY ss_items.ITEM_ID",
        )

    def test_no_order_by_or_qualifiers(self):
        sql = "SELECT 1 FROM ss_items"
        self.assertEqual(self.qualify(sql), sql)
        sql = "SELECT 1 FROM ss_items ORDER BY item_id"
        self.assertEqual(self.qualify(sql, {}), sql)


class TestNetezzaDayDurations(unittest.TestCase):
    def test_plus_and_minus_n_days_are_day_intervals(self):
        tree = parse_one(
            "SELECT CAST('2000-02-01' AS DATE) + 30 days, d - 14 DAY, (d + 5 days) AS x FROM t "
            "WHERE d BETWEEN CAST('2000-02-01' AS DATE) AND (CAST('2000-02-01' AS DATE) + 60 days)",
            read="netezza",
        )
        self.assertEqual(
            tree.sql("duckdb"),
            "SELECT CAST('2000-02-01' AS DATE) + INTERVAL '30' DAY, d - INTERVAL '14' DAY, "
            "(d + INTERVAL '5' DAY) AS x FROM t WHERE d BETWEEN CAST('2000-02-01' AS DATE) "
            "AND (CAST('2000-02-01' AS DATE) + INTERVAL '60' DAY)",
        )
        self.assertEqual(
            parse_one("SELECT d + 60 days", read="netezza"),
            parse_one("SELECT d + INTERVAL 60 DAY", read="netezza"),
        )

    def test_other_shapes_are_unchanged(self):
        for sql in (
            "SELECT a + 3 * 2 FROM t",
            "SELECT a + 3 AS days FROM t",
            "SELECT a + 1.5 days FROM t",
            "SELECT days FROM t",
        ):
            with self.subTest(sql=sql):
                try:
                    expected = parse_one(sql, read="postgres")
                except sqlglot.errors.ParseError:
                    continue
                self.assertEqual(parse_one(sql, read="netezza"), expected)


class TestQuestDBDecimalRewrites(unittest.TestCase):
    def test_filters_preserve_grouping_and_do_not_change_unrelated_lists(self):
        tree = parse_one(
            "SELECT price IN (1, NULL) FROM t WHERE price IN (1.25, 3) AND id IN (1, 2)"
        )
        result = questdb_decimal_in_filters(tree, {"PRICE"})
        self.assertEqual(
            result.sql("questdb"),
            "SELECT price IN (1, NULL) FROM t WHERE (price = 1.25m OR price = 3) AND id IN (1, 2)",
        )
        self.assertIn("price IN (1.25, 3)", tree.sql())
        self.assertIs(questdb_decimal_in_filters(tree, {"price"}, copy=False), tree)
        self.assertEqual(tree, result)

    def test_subqueries_expressions_and_negated_compounds_keep_three_valued_logic(self):
        for condition in (
            "price IN (SELECT v FROM t2)",
            "price IN (1, other_price)",
            "NOT (price IN (1, NULL) OR flag)",
            "price IN (1, NULL) IS NULL",
        ):
            tree = parse_one(f"SELECT * FROM t WHERE {condition}")
            self.assertEqual(questdb_decimal_in_filters(tree, {"price"}), tree)

    def test_keep_decimal_ratios_distinct_from_explicit_floating_division(self):
        tree = parse_one(
            "SELECT price / (total / 3), CAST(price AS DOUBLE) / total, a / b FROM t",
            read="duckdb",
        )
        result = questdb_decimal_division(tree, lambda x: x.name in {"price", "total"})
        self.assertEqual(
            result.sql("questdb"),
            "SELECT CAST(price AS DECIMAL(76, 18)) / (CAST(total AS DECIMAL(76, 18)) / 3), "
            "CAST(price AS DOUBLE) / CAST(total AS DOUBLE), CAST(a AS DOUBLE) / b FROM t",
        )

    def test_division_never_pairs_a_decimal_with_a_double(self):
        for sql, expected in (
            ("SUM(price) / 7.0", "CAST(SUM(price) AS DECIMAL(76, 18)) / 7.0m"),
            ("1.5 / price", "CAST(1.5m AS DECIMAL(76, 18)) / price"),
            ("price / (2.5 * 2)", "CAST(price AS DECIMAL(76, 18)) / (2.5m * 2)"),
            ("price / 1e3", "CAST(price AS DOUBLE) / 1e3"),
            ("price / STDDEV_SAMP(price)", "CAST(price AS DOUBLE) / STDDEV_SAMP(price)"),
            (
                "price / APPROX_PERCENTILE(rate, 0.5, 5)",
                "CAST(price AS DOUBLE) / APPROX_PERCENTILE(rate, 0.5, 5)",
            ),
            ("price / rate", "CAST(price AS DOUBLE) / rate"),
            ("rate / price", "rate / CAST(price AS DOUBLE)"),
            ("price / (rate * 1.5)", "CAST(price AS DOUBLE) / (rate * 1.5)"),
            (
                "price / (CAST(total AS DOUBLE) / 3)",
                "CAST(price AS DOUBLE) / (CAST(total AS DOUBLE) / 3)",
            ),
            (
                "price / CASE WHEN rate > 1.5 THEN 2.5 ELSE total END",
                "CAST(price AS DECIMAL(76, 18)) / CASE WHEN rate > 1.5 THEN 2.5m ELSE total END",
            ),
            (
                "price / (a / 2.5)",
                "CAST(price AS DECIMAL(76, 18)) / (CAST(a AS DECIMAL(76, 18)) / 2.5m)",
            ),
            (
                "price / (1.0 / 3)",
                "CAST(price AS DECIMAL(76, 18)) / (CAST(1.0m AS DECIMAL(76, 18)) / 3)",
            ),
            ("price / (a / 2)", "CAST(price AS DECIMAL(76, 18)) / (a / 2)"),
            ("rate / 7.0", "rate / 7.0"),
        ):
            with self.subTest(sql=sql):
                result = questdb_decimal_division(
                    parse_one(sql, read="postgres"),
                    lambda x: x.name in {"price", "total"},
                    is_double=lambda x: x.name == "rate",
                )
                self.assertEqual(result.sql("questdb"), expected)

    def test_nested_quotients_keep_one_type_when_the_source_division_is_untyped(self):
        for sql, expected in (
            (
                "rate / (price / total)",
                "rate / CAST((CAST(price AS DECIMAL(76, 18)) / total) AS DOUBLE)",
            ),
            (
                "1e0 / (price / 2.5)",
                "1e0 / CAST((CAST(price AS DECIMAL(76, 18)) / 2.5m) AS DOUBLE)",
            ),
            ("price / (a / b)", "CAST(price AS DOUBLE) / (CAST(a AS DOUBLE) / b)"),
            ("price / (a / 2.5)", "CAST(price AS DOUBLE) / (CAST(a AS DOUBLE) / 2.5)"),
        ):
            with self.subTest(sql=sql):
                result = questdb_decimal_division(
                    parse_one(sql, read="duckdb"),
                    lambda x: isinstance(x, exp.Column) and x.name in {"price", "total"},
                    is_double=lambda x: x.name == "rate",
                )
                self.assertEqual(result.sql("questdb"), expected)

    def test_only_double_statistics_convert_decimal_values_to_double(self):
        tree = parse_one(
            "SELECT AVG(total), SUM(total), STDDEV_SAMP(total), CORR(total, price), "
            "APPROX_PERCENTILE(price, 0.5, 5), REGR_SLOPE(price, t), AVG(t) FROM sales",
            read="questdb",
        )
        result = questdb_decimal_aggregates(tree, lambda x: x.name in {"price", "total"})
        self.assertEqual(
            result.sql("questdb"),
            "SELECT AVG(CAST(total AS DECIMAL(76, 18))), SUM(total), "
            "STDDEV_SAMP(CAST(total AS DOUBLE)), CORR(CAST(total AS DOUBLE), CAST(price AS DOUBLE)), "
            "APPROX_PERCENTILE(CAST(price AS DOUBLE), 0.5, 5), "
            "REGR_SLOPE(CAST(price AS DOUBLE), t), AVG(t) FROM sales",
        )

    def test_fractional_literals_stay_decimal_in_aggregates_and_assignments(self):
        aggregates = parse_one("SELECT AVG(price * 1.1), STDDEV_SAMP(price * 1.1)", read="questdb")
        self.assertEqual(
            questdb_decimal_aggregates(aggregates, lambda x: "price" in x.sql()).sql("questdb"),
            "SELECT AVG(CAST(price * 1.1m AS DECIMAL(76, 18))), "
            "STDDEV_SAMP(CAST(price * 1.1m AS DOUBLE))",
        )
        quotients = parse_one("SELECT AVG(price / 2.5), STDDEV_SAMP(price / 2.5), AVG(price / 1e0)")
        self.assertEqual(
            questdb_decimal_aggregates(quotients, lambda x: "price" in x.sql()).sql("questdb"),
            "SELECT AVG(CAST(CAST(price AS DECIMAL(76, 18)) / 2.5m AS DECIMAL(76, 18))), "
            "STDDEV_SAMP(CAST(CAST(price AS DECIMAL(76, 18)) / 2.5m AS DOUBLE)), "
            "AVG(CAST(price AS DOUBLE) / 1e0)",
        )
        columns = {"t": {"price": "DECIMAL(15, 2)", "rate": "DOUBLE"}}
        for value, expected in (
            ("price * 1.1", "price * 1.1m"),
            ("price / 2.5", "CAST(price AS DECIMAL(76, 18)) / 2.5m"),
            ("price / rate", "CAST(price AS DOUBLE) / rate"),
            ("price * rate * 1.1", "price * rate * 1.1"),
            (
                "CASE WHEN rate > 1.5 THEN price * 1.1 ELSE price END",
                "CASE WHEN rate > 1.5 THEN price * 1.1m ELSE price END",
            ),
        ):
            with self.subTest(value=value):
                result = questdb_decimal_assignments(
                    parse_one(f"UPDATE t SET price = {value}"), columns
                )
                self.assertEqual(
                    result.sql("questdb"),
                    f"UPDATE t SET price = CAST(ROUND({expected}, 2) AS DECIMAL(15, 2))",
                )

        typed = parse_one("UPDATE t SET price = price * (1.0 / 3)", read="postgres")
        self.assertEqual(
            questdb_decimal_assignments(typed, columns).sql("questdb"),
            "UPDATE t SET price = CAST(ROUND(price * (CAST(1.0m AS DECIMAL(76, 18)) / 3), 2) "
            "AS DECIMAL(15, 2))",
        )

    def test_assignment_rounds_once_at_target_scale(self):
        tree = parse_one("UPDATE orders SET p = p * 2 + p / 3, q = q * 2 WHERE p = 1")
        columns = {"orders": {"p": "DECIMAL(15, 2)"}}
        result = questdb_decimal_assignments(tree, columns)
        self.assertEqual(
            result.sql(),
            "UPDATE orders SET p = CAST(ROUND(p * 2 + CAST(p AS DECIMAL(76, 18)) / 3, 2) "
            "AS DECIMAL(15, 2)), q = q * 2 WHERE p = 1",
        )
        self.assertEqual(questdb_decimal_assignments(result, columns), result)
        self.assertEqual(questdb_decimal_assignments(tree, {"other": columns["orders"]}), tree)
        self.assertIs(questdb_decimal_assignments(tree, columns, copy=False), tree)
        self.assertEqual(tree, result)


class TestExactDecimalQuotients(unittest.TestCase):
    @staticmethod
    def duckdb(sql, *args, **kwargs):
        return exact_decimal_quotients(parse_one(sql, read="duckdb"), *args, **kwargs).sql("duckdb")

    def test_cast_of_a_quotient_becomes_scaled_integer_division(self):
        self.assertEqual(
            self.duckdb("SELECT CAST(a / b AS DECIMAL(10, 2)) FROM t"),
            "SELECT CAST(CAST((CASE WHEN (CAST(a * 1000000 AS INT128) < 0) <> "
            "(CAST(b * 1000000 AS INT128) < 0) THEN -1 ELSE 1 END) * "
            "((2 * ABS(CAST(a * 1000000 AS INT128)) * 100 + ABS(CAST(b * 1000000 AS INT128))) "
            "// (2 * NULLIF(ABS(CAST(b * 1000000 AS INT128)), 0))) AS DECIMAL(38, 0)) "
            "* CAST(0.01 AS DECIMAL(2, 2)) AS DECIMAL(10, 2)) FROM t",
        )

    def test_operand_scale_sets_the_multiplier(self):
        sql = self.duckdb("SELECT CAST(a / b AS DECIMAL(10, 2)) FROM t", operand_scale=4)
        self.assertIn("CAST(a * 10000 AS INT128)", sql)
        self.assertNotIn("1000000", sql)

    def test_scale_zero_has_no_fractional_multiplier(self):
        sql = self.duckdb("SELECT CAST(a / b AS DECIMAL(5, 0)) FROM t")
        self.assertTrue(sql.endswith("AS DECIMAL(38, 0)) AS DECIMAL(5, 0)) FROM t"), sql)
        self.assertIn("* 1 + ABS(", sql)
        self.assertNotIn("0.01", sql)

    def test_parenthesised_quotient_and_compound_operands(self):
        sql = self.duckdb("SELECT CAST((a * 100 / NULLIF(c, 0)) AS DECIMAL(8, 2)) FROM t")
        self.assertNotIn(" / ", sql)
        self.assertIn("CAST((a * 100) * 1000000 AS INT128)", sql)
        self.assertIn("CAST(NULLIF(c, 0) * 1000000 AS INT128)", sql)

    def test_rewrite_is_idempotent(self):
        once = self.duckdb(
            "SELECT CAST(a / b AS DECIMAL(10, 2)), CAST(a / b AS DECIMAL(5, 0)) FROM t"
        )
        self.assertEqual(self.duckdb(once), once)

    def test_division_that_is_not_directly_under_a_decimal_cast_is_untouched(self):
        for sql in (
            "SELECT a / b FROM t",
            "SELECT CAST(a / b AS DOUBLE) FROM t",
            "SELECT CAST(a / b AS INTEGER) FROM t",
            "SELECT CAST(a AS DECIMAL(10, 2)) FROM t",
            "SELECT CAST(a / b + 1 AS DECIMAL(10, 2)) FROM t",
            "SELECT CAST(ROUND(a / b, 2) AS DECIMAL(10, 2)) FROM t",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(self.duckdb(sql), parse_one(sql, read="duckdb").sql("duckdb"))

    def test_decimal_without_precision_and_scale_is_untouched(self):
        tree = parse_one("SELECT CAST(a / b AS DECIMAL) FROM t")
        self.assertEqual(
            exact_decimal_quotients(tree).sql(), "SELECT CAST(a / b AS DECIMAL) FROM t"
        )

    def test_rewrites_only_the_casts_inside_a_larger_query(self):
        sql = self.duckdb(
            "SELECT x / y AS bare, CAST(SUM(a) / SUM(b) AS DECIMAL(10, 2)) AS yield "
            "FROM t WHERE c / d > 1 GROUP BY x HAVING CAST(p / q AS DECIMAL(5, 2)) > 0"
        )
        self.assertIn("SELECT x / y AS bare", sql)
        self.assertIn("WHERE c / d > 1", sql)
        self.assertIn("CAST(SUM(a) * 1000000 AS INT128)", sql)
        self.assertIn("CAST(p * 1000000 AS INT128)", sql)
        self.assertEqual(sql.count("//"), 2)

    def test_nested_quotient_cast_is_rewritten_inside_its_parent(self):
        sql = self.duckdb("SELECT CAST(CAST(a / b AS DECIMAL(10, 2)) / c AS DECIMAL(10, 2)) FROM t")
        self.assertNotIn(" / ", sql)
        # The outer division, plus the inner one in each of the two places the dividend appears.
        self.assertEqual(sql.count("//"), 3)
        self.assertEqual(self.duckdb(sql), sql)

    def test_copy_flag(self):
        tree = parse_one("SELECT CAST(a / b AS DECIMAL(10, 2)) FROM t", read="duckdb")
        original = tree.sql("duckdb")
        exact_decimal_quotients(tree)
        self.assertEqual(tree.sql("duckdb"), original)
        exact_decimal_quotients(tree, copy=False)
        self.assertIn("//", tree.sql("duckdb"))


def duckdb_to(dialect, func, sql, *args, **kwargs):
    return func(parse_one(sql, read="duckdb"), *args, **kwargs).sql(dialect)


class TestClickHouseTpcdiRewrites(unittest.TestCase):
    def test_statement_timestamp_is_opt_in_and_preserves_explicit_arguments(self):
        tree = parse_one(
            "SELECT CURRENT_TIMESTAMP, CURRENT_TIMESTAMP(0), CURRENT_TIMESTAMP(3), "
            "'CURRENT_TIMESTAMP', now64(9)",
            read="postgres",
        )
        default = (
            "SELECT CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(0), CURRENT_TIMESTAMP(3), "
            "'CURRENT_TIMESTAMP', now64(9)"
        )
        self.assertEqual(
            clickhouse_statement_timestamp(tree).sql("clickhouse"),
            "SELECT now64(6), CURRENT_TIMESTAMP(0), CURRENT_TIMESTAMP(3), "
            "'CURRENT_TIMESTAMP', now64(9)",
        )
        self.assertEqual(tree.sql("clickhouse"), default)

    def test_statement_timestamp_rewrites_root_and_updates_children_in_place(self):
        timestamp = parse_one("CURRENT_TIMESTAMP", read="duckdb")
        self.assertEqual(clickhouse_statement_timestamp(timestamp).sql("clickhouse"), "now64(6)")
        tree = parse_one("SELECT CURRENT_TIMESTAMP AS ts", read="duckdb")
        clickhouse_statement_timestamp(tree, copy=False)
        self.assertEqual(tree.sql("clickhouse"), "SELECT now64(6) AS ts")

    def test_wide_date_types_cast_dates_and_timestamps(self):
        self.assertEqual(
            duckdb_to(
                "clickhouse",
                wide_date_types,
                "SELECT CAST(x AS DATE), DATE '1800-01-01', CAST(y AS TIMESTAMP), "
                "TRY_CAST(z AS TIMESTAMP), CAST(w AS DECIMAL(8, 2)), CAST(v AS TIMESTAMPTZ)",
            ),
            "SELECT CAST(x AS Nullable(Date32)), CAST('1800-01-01' AS Nullable(Date32)), "
            "CAST(y AS Nullable(DateTime64(6))), CAST(z AS Nullable(DateTime64(6))), "
            "CAST(w AS Nullable(Decimal(8, 2))), CAST(v AS Nullable(DateTime))",
        )

    def test_type_placeholders(self):
        self.assertEqual(
            duckdb_to(
                "clickhouse",
                type_placeholders,
                "SELECT $batch_id, $p FROM t WHERE c = $batch_id",
                {"batch_id": "INT"},
                default="VARCHAR",
            ),
            "SELECT {batch_id: Int32}, {p: String} FROM t WHERE c = {batch_id: Int32}",
        )
        with self.assertRaisesRegex(ValueError, "No type for placeholder 'p'"):
            type_placeholders(parse_one("SELECT $p", read="duckdb"), {})

    def test_strptime_is_parse_date_time64(self):
        self.assertEqual(
            parse_one(
                "SELECT strptime(l, '%Y%m%d'), strptime(l, '%Y%m%d-%H%M%S')", read="duckdb"
            ).sql("clickhouse"),
            "SELECT parseDateTime64(l, '%Y%m%d'), parseDateTime64(l, '%Y%m%d-%H%i%S')",
        )

    def test_text_columns_compared_with_numbers_are_cast(self):
        self.assertEqual(
            duckdb_to(
                "duckdb",
                cast_compared_columns,
                "SELECT 1 FROM t WHERE (SELECT messageData FROM m WHERE m.b = 1) = (SELECT SUM(v) FROM a) "
                "AND t.messageData = 5 AND t.messageData = 'x' AND messageData = other "
                "AND messageData <> COUNT(*)",
                {"MESSAGEDATA": "BIGINT"},
            ),
            "SELECT 1 FROM t WHERE (SELECT CAST(messageData AS BIGINT) FROM m WHERE m.b = 1) = "
            "(SELECT SUM(v) FROM a) AND CAST(t.messageData AS BIGINT) = 5 AND t.messageData = 'x' "
            "AND messageData = other AND CAST(messageData AS BIGINT) <> COUNT(*)",
        )

    def test_lowercase_identifiers_reach_ddl_etl_and_audit_shapes(self):
        for sql, expected in (
            (
                "CREATE TABLE DimBroker (SK_BrokerID BIGINT NOT NULL, IsCurrent BOOLEAN)",
                "CREATE TABLE dimbroker (sk_brokerid Nullable(Int64) NOT NULL, iscurrent Nullable(Bool))",
            ),
            (
                "INSERT INTO DImessages (BatchID, MessageText) SELECT BatchID, MessageText FROM Audit AS A",
                "INSERT INTO dimessages (batchid, messagetext) SELECT batchid, messagetext FROM audit AS a",
            ),
            (
                "SELECT 'Test' AS Test, (SELECT MAX(Value) FROM Audit WHERE BatchID = A.BatchID) AS Result "
                "FROM Audit AS A",
                "SELECT 'Test' AS test, (SELECT MAX(value) FROM audit WHERE batchid = a.batchid) AS result "
                "FROM audit AS a",
            ),
        ):
            with self.subTest(sql):
                self.assertEqual(
                    duckdb_to("clickhouse", lowercase_identifiers, sql, [".*"]), expected
                )

    def test_interval_frame_becomes_a_self_join(self):
        self.assertEqual(
            duckdb_to(
                "duckdb",
                range_windows_to_self_join,
                "SELECT d, max(h) OVER w AS hi, count(*) OVER w AS c FROM t WHERE b = 1 "
                "WINDOW w AS (PARTITION BY s ORDER BY d RANGE BETWEEN INTERVAL '1 year -1 day' "
                "PRECEDING AND CURRENT ROW)",
            ),
            "WITH __w0 AS (SELECT *, ROW_NUMBER() OVER () AS __rid FROM t WHERE b = 1) "
            "SELECT cur.d AS d, MAX(prev.h) AS hi, COUNT(*) AS c FROM __w0 AS cur JOIN __w0 AS prev "
            "ON (prev.s IS NOT DISTINCT FROM cur.s) AND prev.d <= cur.d AND "
            "prev.d >= cur.d - INTERVAL '1' YEAR + INTERVAL '1' DAY GROUP BY cur.__rid, cur.d",
        )

    def test_partition_columns_match_with_plain_equality_when_not_null_safe(self):
        self.assertEqual(
            duckdb_to(
                "duckdb",
                range_windows_to_self_join,
                "SELECT d, max(h) OVER (PARTITION BY s, r ORDER BY d RANGE BETWEEN 7 PRECEDING "
                "AND CURRENT ROW) AS hi FROM t",
                partition_null_safe=False,
            ),
            "WITH __w0 AS (SELECT *, ROW_NUMBER() OVER () AS __rid FROM t) "
            "SELECT cur.d AS d, MAX(prev.h) AS hi FROM __w0 AS cur JOIN __w0 AS prev "
            "ON prev.s = cur.s AND prev.r = cur.r AND prev.d <= cur.d AND prev.d >= cur.d - 7 "
            "GROUP BY cur.__rid, cur.d",
        )

    def test_numeric_frame_offset(self):
        self.assertEqual(
            duckdb_to(
                "duckdb",
                range_windows_to_self_join,
                "SELECT d, sum(h) OVER (ORDER BY d RANGE BETWEEN 7 PRECEDING AND CURRENT ROW) AS s7 FROM t",
            ),
            "WITH __w0 AS (SELECT *, ROW_NUMBER() OVER () AS __rid FROM t) "
            "SELECT cur.d AS d, SUM(prev.h) AS s7 FROM __w0 AS cur JOIN __w0 AS prev "
            "ON prev.d <= cur.d AND prev.d >= cur.d - 7 GROUP BY cur.__rid, cur.d",
        )

    def test_windows_outside_the_contract_are_left_alone(self):
        frame = "RANGE BETWEEN 7 PRECEDING AND CURRENT ROW"
        for sql in (
            "SELECT d, max(h) OVER (ORDER BY d ROWS BETWEEN 3 PRECEDING AND CURRENT ROW) FROM t",
            f"SELECT d, max(h) OVER (ORDER BY d {frame}) + d FROM t",
            f"SELECT d, max(h) OVER (ORDER BY d {frame}), min(h) OVER (ORDER BY d) FROM t",
            f"SELECT x.d, max(h) OVER (ORDER BY d {frame}) FROM t x JOIN u ON TRUE",
            f"SELECT d, first_value(h) OVER (ORDER BY d {frame}) FROM t",
            f"SELECT DISTINCT d, max(h) OVER (ORDER BY d {frame}) FROM t",
            "SELECT d, max(h) OVER (ORDER BY d DESC RANGE BETWEEN 7 PRECEDING AND CURRENT ROW) FROM t",
        ):
            with self.subTest(sql):
                self.assertEqual(
                    duckdb_to("duckdb", range_windows_to_self_join, sql),
                    parse_one(sql, read="duckdb").sql("duckdb"),
                )

    def test_range_rewrite_in_place_for_a_root_select(self):
        tree = parse_one(
            "SELECT d, max(h) OVER (ORDER BY d RANGE BETWEEN 7 PRECEDING AND CURRENT ROW) AS m FROM t",
            read="duckdb",
        )
        before = tree.sql("duckdb")
        range_windows_to_self_join(tree)
        self.assertEqual(tree.sql("duckdb"), before)
        range_windows_to_self_join(tree, copy=False)
        self.assertIn("__rid", tree.sql("duckdb"))


class TestCalendarRangeExtremes(unittest.TestCase):
    def test_shapes_outside_the_contract_are_left_alone(self):
        year = "RANGE BETWEEN INTERVAL '1 year -1 day' PRECEDING AND CURRENT ROW"
        over = f"OVER (PARTITION BY s ORDER BY d {year})"
        columns = {"t": {"d": "DATE", "ts": "TIMESTAMP"}}
        for sql in (
            f"SELECT d, SUM(h) {over} FROM t",
            f"SELECT d, MAX(h) OVER (ORDER BY ts {year}) FROM t",
            f"SELECT d, MAX(h) OVER (w ORDER BY d {year}) FROM t WINDOW w AS (PARTITION BY s)",
            f"SELECT d, MAX(h) OVER x FROM t WINDOW w AS (PARTITION BY s), x AS (w ORDER BY d {year})",
            "SELECT d, MAX(h) OVER (ORDER BY d RANGE BETWEEN INTERVAL '1 month -1 day' "
            "PRECEDING AND CURRENT ROW) FROM t",
            f"SELECT d, ARG_MAX(h, d) {over} FROM t",
            f"SELECT d, ARG_MAX(d, h) {over} FROM t",
            f"SELECT d, ARG_MAX(d, CAST(h AS BIGINT) * 1000 + DATE_DIFF('day', DATE '1800-01-01', d)) "
            f"{over} FROM t",
            f"SELECT d, ARG_MAX(d, h * 100000000 + DATE_DIFF('day', DATE '1800-01-01', d)) "
            f"{over} FROM t",
            f"SELECT d, listed, ARG_MAX(d, CAST(h AS BIGINT) * 100000000 + DATE_DIFF('day', listed, d)) "
            f"{over} FROM t",
            f"SELECT d, MAX(h) {over} FROM t USING SAMPLE 1 ROWS",
            f"SELECT d, MAX(h) {over} INTO u FROM t",
            f"SELECT h + 1, MAX(h) {over} FROM t",
            f"SELECT d, MAX(h) {over} + d FROM t",
            f"SELECT d, MAX(h) {over} FROM t JOIN u ON TRUE",
        ):
            with self.subTest(sql):
                self.assertEqual(
                    year_window_extremes_to_month_joins(parse_one(sql, read="duckdb"), columns).sql(
                        "duckdb"
                    ),
                    parse_one(sql, read="duckdb").sql("duckdb"),
                )


class TestPostgresTpcdiRewrites(unittest.TestCase):
    def test_ignore_nulls_becomes_an_array_element(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                ignore_nulls_to_array_agg,
                "SELECT last_value(x IGNORE NULLS) OVER w AS a, "
                "first_value(x IGNORE NULLS) OVER (PARTITION BY g ORDER BY i) AS b FROM t "
                "WINDOW w AS (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
            ),
            "SELECT (ARRAY_AGG(x) FILTER(WHERE NOT x IS NULL) OVER w)"
            "[ARRAY_LENGTH(ARRAY_AGG(x) FILTER(WHERE NOT x IS NULL) OVER w, 1)] AS a, "
            "(ARRAY_AGG(x) FILTER(WHERE NOT x IS NULL) OVER (PARTITION BY g ORDER BY i))[1] AS b "
            "FROM t WINDOW w AS (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
        )

    def test_star_exclude_is_expanded_from_the_columns_given(self):
        columns = {"t": ["a", "filename", "b"], "u": ["c"]}
        for sql, expected in (
            ("SELECT * EXCLUDE (filename), 1 AS z FROM t", "SELECT a, b, 1 AS z FROM t"),
            (
                "SELECT x.* EXCLUDE (a) FROM t AS x JOIN u ON TRUE",
                "SELECT x.filename, x.b FROM t AS x JOIN u ON TRUE",
            ),
            (
                "WITH c AS (SELECT * EXCLUDE (b) FROM t), d AS (SELECT *, 1 AS n FROM c) "
                "SELECT * EXCLUDE (n) FROM d",
                "WITH c AS (SELECT a, filename FROM t), d AS (SELECT *, 1 AS n FROM c) SELECT a, filename FROM d",
            ),
        ):
            with self.subTest(sql):
                self.assertEqual(duckdb_to("postgres", expand_star_exclude, sql, columns), expected)

    def test_star_exclude_refuses_what_it_cannot_expand(self):
        for sql, message in (
            ("SELECT * EXCLUDE (a) FROM unknown", "Unknown columns"),
            ("SELECT * EXCLUDE (zzz) FROM t", "not columns"),
            ("SELECT * EXCLUDE (a) REPLACE (1 AS b) FROM t", "REPLACE or RENAME"),
        ):
            with self.subTest(sql), self.assertRaisesRegex(ValueError, message):
                expand_star_exclude(parse_one(sql, read="duckdb"), {"t": ["a", "b"]})

    def test_try_cast_checks_the_text_form_first(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                try_cast_to_input_check,
                "SELECT TRY_CAST(x AS BIGINT), TRY_CAST(y AS DECIMAL(8, 2)) FROM t",
            ),
            "SELECT CASE WHEN PG_INPUT_IS_VALID(CAST(x AS TEXT), 'BIGINT') THEN CAST(x AS BIGINT) END, "
            "CASE WHEN PG_INPUT_IS_VALID(CAST(y AS TEXT), 'DECIMAL(8, 2)') "
            "THEN CAST(y AS DECIMAL(8, 2)) END FROM t",
        )

    def test_create_or_replace_table_becomes_drop_and_create(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                create_or_replace_table_to_drop_create,
                "CREATE OR REPLACE TABLE x AS SELECT 1 AS a",
            ),
            "DROP TABLE IF EXISTS x; CREATE TABLE x AS SELECT 1 AS a",
        )
        for sql in (
            "CREATE TABLE x AS SELECT 1",
            "CREATE OR REPLACE VIEW v AS SELECT 1",
            "SELECT 1",
        ):
            self.assertEqual(
                duckdb_to("postgres", create_or_replace_table_to_drop_create, sql),
                parse_one(sql, read="duckdb").sql("postgres"),
            )

    def test_arg_extremes_become_ordered_array_elements(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                arg_extremes_to_array_agg,
                "SELECT g, arg_max(a, b), arg_min(a, b) FILTER (WHERE c > 1) FROM t GROUP BY g",
            ),
            "SELECT g, (ARRAY_AGG(a ORDER BY b DESC NULLS LAST) FILTER(WHERE NOT a IS NULL AND NOT b IS NULL))[1], "
            "(ARRAY_AGG(a ORDER BY b ASC) FILTER(WHERE c > 1 AND (NOT a IS NULL AND NOT b IS NULL)))[1] "
            "FROM t GROUP BY g",
        )
        sql = "SELECT arg_max(a, b) OVER (ORDER BY c), arg_max(a, b, 3) FROM t"
        self.assertEqual(
            duckdb_to("duckdb", arg_extremes_to_array_agg, sql),
            parse_one(sql, read="duckdb").sql("duckdb"),
        )

    def test_regexp_extract_becomes_a_regexp_match_element(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                regexp_extract_to_regexp_match,
                "SELECT regexp_extract(f, '[/\\\\]B([0-9]+)', 1), regexp_extract(f, 'a(b)')",
            ),
            "SELECT CASE WHEN f IS NULL THEN NULL ELSE COALESCE((REGEXP_MATCH(f, '[/\\\\]B([0-9]+)'))[1], '') END, "
            "CASE WHEN f IS NULL THEN NULL ELSE COALESCE((REGEXP_MATCH(f, '(a(b))'))[1], '') END",
        )
        for sql in ("SELECT regexp_extract(f, p)", "SELECT regexp_extract(f, 'a(b)', 1, 'i')"):
            self.assertEqual(
                duckdb_to("duckdb", regexp_extract_to_regexp_match, sql),
                parse_one(sql, read="duckdb").sql("duckdb"),
            )


class TestNullForSingleRowSampleAggregates(unittest.TestCase):
    def rewrite(self, sql, read="clickhouse"):
        return null_for_single_row_sample_aggregates(parse_one(sql, read=read)).sql("clickhouse")

    def test_each_sample_spelling_is_guarded(self):
        for spelling in ("STDDEV_SAMP", "VAR_SAMP", "STDDEV", "VARIANCE", "stddevSamp", "varSamp"):
            with self.subTest(spelling=spelling):
                out = self.rewrite(f"SELECT {spelling}(x) FROM t GROUP BY g")
                self.assertTrue(out.startswith("SELECT CASE WHEN COUNT(x) > 1 THEN "), out)
                self.assertTrue(out.endswith(" ELSE NULL END FROM t GROUP BY g"), out)

    def test_population_aggregates_and_other_calls_are_untouched(self):
        sql = "SELECT STDDEV_POP(x), VAR_POP(x), AVG(x) FROM t"
        self.assertEqual(self.rewrite(sql), clickhouse(sql, lambda tree: tree))

    def test_filter_and_window_are_copied_onto_the_count(self):
        self.assertEqual(
            self.rewrite("SELECT STDDEV_SAMP(x) FILTER (WHERE y > 1) FROM t", read="postgres"),
            "SELECT CASE WHEN COUNT(x) FILTER(WHERE y > 1) > 1 THEN STDDEV_SAMP(x) FILTER(WHERE y > 1) ELSE NULL END FROM t",
        )
        self.assertIn(
            "COUNT(x) OVER (PARTITION BY g) > 1",
            self.rewrite("SELECT VAR_SAMP(x) OVER (PARTITION BY g) FROM t", read="postgres"),
        )

    def test_applying_twice_changes_nothing(self):
        once = null_for_single_row_sample_aggregates(
            parse_one("SELECT STDDEV_SAMP(x) / AVG(x) FROM t", read="clickhouse")
        )
        self.assertEqual(
            null_for_single_row_sample_aggregates(once).sql("clickhouse"), once.sql("clickhouse")
        )

    def test_a_guard_that_does_not_match_is_not_trusted(self):
        for sql in (
            "SELECT CASE WHEN COUNT(x) > 0 THEN STDDEV_SAMP(x) ELSE NULL END FROM t",
            "SELECT CASE WHEN COUNT(y) > 1 THEN STDDEV_SAMP(x) ELSE NULL END FROM t",
            "SELECT CASE WHEN COUNT(x) > 1 THEN STDDEV_SAMP(x) FILTER (WHERE y > 1) ELSE NULL END FROM t",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(self.rewrite(sql).count("CASE WHEN"), 2)

    def test_input_is_not_mutated_by_default(self):
        tree = parse_one("SELECT STDDEV_SAMP(x) FROM t", read="clickhouse")
        null_for_single_row_sample_aggregates(tree)
        self.assertEqual(tree.sql("clickhouse"), "SELECT STDDEV_SAMP(x) FROM t")


class TestPostgresUnionAndDistinctDriver(unittest.TestCase):
    def pg(self, func, sql, *args):
        return func(parse_one(sql, read="duckdb"), *args).sql("postgres")

    def test_union_null_columns_are_typed_in_every_branch(self):
        self.assertEqual(
            self.pg(
                cast_union_null_columns,
                "SELECT 'a' AS t, NULL AS b, NULL AS c UNION SELECT 'b', NULL, NULL "
                "UNION ALL (SELECT 'c', 1, NULL)",
                {"b": "INT"},
            ),
            "SELECT 'a' AS t, CAST(NULL AS INT) AS b, NULL AS c UNION SELECT 'b', "
            "CAST(NULL AS INT), NULL UNION ALL (SELECT 'c', 1, NULL)",
        )

    def test_union_null_columns_ignore_stars_inside_aggregates(self):
        self.assertEqual(
            self.pg(
                cast_union_null_columns,
                "SELECT 'a' AS t, NULL AS Batch UNION SELECT 'b', count(*) FROM x",
                {"Batch": "INT"},
            ),
            "SELECT 'a' AS t, CAST(NULL AS INT) AS Batch UNION SELECT 'b', COUNT(*) FROM x",
        )

    def test_union_null_columns_skip_connected_by_name_chains(self):
        by_name = "SELECT NULL AS b, 1 AS d UNION ALL BY NAME SELECT NULL AS d, 2 AS b"
        for sql in (
            by_name,
            "SELECT NULL AS b UNION BY NAME SELECT NULL AS d",
            f"({by_name}) UNION ALL SELECT NULL, 3",
            f"SELECT NULL AS b, 3 AS d UNION ALL ({by_name})",
            "SELECT NULL AS b UNION BY NAME (SELECT NULL AS b UNION SELECT 2)",
        ):
            with self.subTest(sql):
                tree = parse_one(sql, read="duckdb")
                expected = tree.sql("duckdb")
                cast_union_null_columns(tree, {"b": "INT"}, copy=False)
                self.assertEqual(tree.sql("duckdb"), expected)

    def test_union_null_columns_still_type_independent_positions(self):
        tree = parse_one(
            "WITH t AS (SELECT NULL AS b, NULL AS B, NULL AS c UNION ALL SELECT 1, 2, NULL AS d) "
            "SELECT NULL AS c UNION BY NAME SELECT 2 AS c",
            read="duckdb",
        )
        rewritten = cast_union_null_columns(tree, {"b": "INT", "c": "INT"})
        self.assertEqual(
            rewritten.sql("duckdb"),
            "WITH t AS (SELECT NULL AS b, NULL AS B, CAST(NULL AS INT) AS c "
            "UNION ALL SELECT 1, 2, CAST(NULL AS INT) AS d) "
            "SELECT NULL AS c UNION BY NAME SELECT 2 AS c",
        )
        self.assertNotIn("CAST(", tree.sql("duckdb"))

    def test_union_null_columns_leave_other_shapes_alone(self):
        for sql in (
            "SELECT NULL AS b",
            "SELECT 'a' AS t, NULL AS c UNION SELECT 'b', NULL",
            "SELECT NULL AS b INTERSECT SELECT NULL",
            "SELECT * FROM (SELECT NULL AS b) AS s",
            "SELECT 1 AS x, NULL AS b UNION SELECT * FROM t",
            "SELECT 1 AS x, NULL AS b UNION SELECT t.* FROM t",
        ):
            with self.subTest(sql):
                self.assertEqual(
                    self.pg(cast_union_null_columns, sql, {"b": "INT"}),
                    parse_one(sql, read="duckdb").sql("postgres"),
                )

    def test_distinct_driver_becomes_a_derived_table(self):
        self.assertEqual(
            self.pg(
                distinct_driver_to_derived_table,
                "SELECT DISTINCT 'x' AS t, a.BatchID + 1 FROM Audit a "
                "WHERE BatchID > 1 AND a.BatchID < 9 ORDER BY 1",
                ["BatchID"],
            ),
            "SELECT DISTINCT 'x' AS t, a.BatchID + 1 FROM (SELECT DISTINCT BatchID FROM Audit "
            "WHERE BatchID > 1 AND BatchID < 9) AS a ORDER BY 1",
        )
        self.assertEqual(
            self.pg(
                distinct_driver_to_derived_table, "SELECT DISTINCT 1 FROM s.Audit", ["BatchID"]
            ),
            "SELECT DISTINCT 1 FROM (SELECT DISTINCT BatchID FROM s.Audit) AS Audit",
        )

    def test_distinct_driver_leaves_other_shapes_alone(self):
        for sql in (
            "SELECT DISTINCT a.BatchID, a.Other FROM Audit a WHERE BatchID = 1",
            "SELECT DISTINCT BatchID FROM Audit a WHERE Other = 1",
            "SELECT DISTINCT a.BatchID FROM Audit a JOIN b ON a.BatchID = b.BatchID",
            "SELECT BatchID FROM Audit a WHERE BatchID = 1",
            "SELECT DISTINCT BatchID FROM Audit a GROUP BY BatchID",
            "SELECT DISTINCT * FROM Audit a",
            "SELECT DISTINCT COUNT(BatchID) FROM Audit a WHERE BatchID > 1",
            "SELECT DISTINCT BatchID FROM Audit a TABLESAMPLE (10 PERCENT)",
            "SELECT DISTINCT BatchID, (SELECT MAX(x) FROM t) FROM Audit a",
            "SELECT DISTINCT BatchID, ROW_NUMBER() OVER (ORDER BY BatchID) FROM Audit a",
            "SELECT DISTINCT BatchID FROM (SELECT BatchID FROM Audit) a",
        ):
            with self.subTest(sql):
                self.assertEqual(
                    self.pg(distinct_driver_to_derived_table, sql, ["BatchID"]),
                    parse_one(sql, read="duckdb").sql("postgres"),
                )


if __name__ == "__main__":
    unittest.main()
