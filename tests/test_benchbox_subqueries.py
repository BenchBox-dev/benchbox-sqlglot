import unittest
from unittest import mock

import sqlglot
from sqlglot import exp
from sqlglot.benchbox.subqueries import (
    _decorrelate_one,
    aggregate_correlated_scalar_subqueries,
    decorrelate_aggregate_scalar_subqueries,
    decorrelate_subqueries,
    in_aggregate_subquery_to_exists,
    not_in_subquery_to_not_exists,
)

SCHEMA = {
    "items": {"i_id": "int", "i_supplier": "int", "i_qty": "int", "i_name": "text"},
    "suppliers": {"s_id": "int", "s_region": "text", "s_comment": "text"},
    "orders": {"o_id": "int", "o_customer": "text", "o_total": "int"},
    "order_lines": {"l_order": "int", "l_qty": "int"},
}


def sql(rewrite, query, read="postgres", write=None, **kwargs):
    return rewrite(sqlglot.parse_one(query, read=read), **kwargs).sql(write or read)


class TestNotInSubqueryToNotExists(unittest.TestCase):
    QUERY = (
        "SELECT i_id FROM items WHERE i_qty > 1 AND i_supplier NOT IN "
        "(SELECT s_id FROM suppliers WHERE s_comment LIKE '%bad%')"
    )

    def test_non_null_columns(self):
        self.assertEqual(
            sql(not_in_subquery_to_not_exists, self.QUERY, non_null_columns=["i_supplier", "s_id"]),
            "SELECT i_id FROM items WHERE i_qty > 1 AND NOT EXISTS(SELECT 1 FROM suppliers WHERE "
            "s_comment LIKE '%bad%' AND s_id = i_supplier)",
        )

    def test_case_insensitive_and_qualified_names(self):
        self.assertEqual(
            sql(
                not_in_subquery_to_not_exists,
                "SELECT i_id FROM items AS i WHERE i.i_supplier NOT IN (SELECT s.s_id FROM suppliers AS s)",
                non_null_columns=["I_SUPPLIER", "S_ID"],
            ),
            "SELECT i_id FROM items AS i WHERE NOT EXISTS(SELECT 1 FROM suppliers AS s WHERE s.s_id = i.i_supplier)",
        )

    def test_unknown_nullability_is_left_alone(self):
        for columns in ([], ["i_supplier"], ["s_id"]):
            with self.subTest(columns=columns):
                self.assertEqual(
                    sql(not_in_subquery_to_not_exists, self.QUERY, non_null_columns=columns),
                    sqlglot.parse_one(self.QUERY, read="postgres").sql("postgres"),
                )

    def test_other_shapes_are_left_alone(self):
        for query in (
            "SELECT 1 FROM items WHERE i_supplier IN (SELECT s_id FROM suppliers)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (1, 2)",
            "SELECT 1 FROM items WHERE i_supplier + 1 NOT IN (SELECT s_id FROM suppliers)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (SELECT s_id, s_region FROM suppliers)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (SELECT s_id + 1 FROM suppliers)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (SELECT s_id FROM suppliers LIMIT 3)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (SELECT s_id FROM suppliers GROUP BY s_id)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (SELECT s_id FROM suppliers UNION SELECT 1)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (SELECT 1)",
            "SELECT 1 FROM items WHERE i_supplier NOT IN (WITH w AS (SELECT s_id FROM suppliers) SELECT s_id FROM w)",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    sql(
                        not_in_subquery_to_not_exists,
                        query,
                        non_null_columns=["i_supplier", "s_id"],
                    ),
                    sqlglot.parse_one(query, read="postgres").sql("postgres"),
                )

    def test_same_unqualified_name_is_skipped(self):
        query = "SELECT 1 FROM items WHERE NOT s_id IN (SELECT s_id FROM suppliers)"
        self.assertEqual(
            sql(not_in_subquery_to_not_exists, query, non_null_columns=["s_id"]), query
        )
        self.assertEqual(
            sql(
                not_in_subquery_to_not_exists,
                "SELECT 1 FROM items AS i WHERE i.s_id NOT IN (SELECT s_id FROM suppliers)",
                non_null_columns=["s_id"],
            ),
            "SELECT 1 FROM items AS i WHERE NOT EXISTS(SELECT 1 FROM suppliers WHERE s_id = i.s_id)",
        )

    def test_nested_and_root(self):
        self.assertEqual(
            sql(
                not_in_subquery_to_not_exists,
                "SELECT 1 FROM items WHERE EXISTS(SELECT 1 FROM orders WHERE o_id NOT IN (SELECT l_order FROM order_lines))",
                non_null_columns=["o_id", "l_order"],
            ),
            "SELECT 1 FROM items WHERE EXISTS(SELECT 1 FROM orders WHERE NOT EXISTS(SELECT 1 FROM order_lines WHERE l_order = o_id))",
        )
        tree = sqlglot.parse_one("a NOT IN (SELECT b FROM u)", read="postgres")
        self.assertEqual(
            not_in_subquery_to_not_exists(tree, ["a", "b"]).sql("postgres"),
            "NOT EXISTS(SELECT 1 FROM u WHERE b = a)",
        )

    def test_copy(self):
        tree = sqlglot.parse_one(self.QUERY, read="postgres")
        not_in_subquery_to_not_exists(tree, ["i_supplier", "s_id"])
        self.assertIn("NOT i_supplier IN", tree.sql("postgres"))
        not_in_subquery_to_not_exists(tree, ["i_supplier", "s_id"], copy=False)
        self.assertNotIn("NOT i_supplier IN", tree.sql("postgres"))


class TestInAggregateSubqueryToExists(unittest.TestCase):
    QUERY = (
        "SELECT o_customer FROM orders WHERE o_id IN "
        "(SELECT l_order FROM order_lines GROUP BY l_order HAVING SUM(l_qty) > 5) AND o_total > 1"
    )

    def test_having_subquery(self):
        self.assertEqual(
            sql(in_aggregate_subquery_to_exists, self.QUERY),
            "SELECT o_customer FROM orders WHERE EXISTS(SELECT 1 FROM (SELECT l_order FROM order_lines "
            "GROUP BY l_order HAVING SUM(l_qty) > 5) AS _in_subquery WHERE _in_subquery.l_order = o_id) "
            "AND o_total > 1",
        )

    def test_alias_and_projection_alias(self):
        self.assertEqual(
            sql(
                in_aggregate_subquery_to_exists,
                "SELECT 1 FROM orders AS o WHERE o.o_id IN "
                "(SELECT l_order AS k FROM order_lines GROUP BY l_order HAVING COUNT(*) > 1)",
                alias="t",
            ),
            "SELECT 1 FROM orders AS o WHERE EXISTS(SELECT 1 FROM (SELECT l_order AS k FROM order_lines "
            "GROUP BY l_order HAVING COUNT(*) > 1) AS t WHERE t.k = o.o_id)",
        )

    def test_group_by_without_having_and_having_clause_context(self):
        self.assertEqual(
            sql(
                in_aggregate_subquery_to_exists,
                "SELECT k FROM t GROUP BY k HAVING k IN (SELECT l_order FROM order_lines GROUP BY l_order)",
            ),
            "SELECT k FROM t GROUP BY k HAVING EXISTS(SELECT 1 FROM (SELECT l_order FROM order_lines "
            "GROUP BY l_order) AS _in_subquery WHERE _in_subquery.l_order = k)",
        )

    def test_or_and_parentheses_are_positive_context(self):
        self.assertEqual(
            sql(
                in_aggregate_subquery_to_exists,
                "SELECT 1 FROM orders WHERE (o_id IN (SELECT l_order FROM order_lines GROUP BY l_order) OR o_total > 1)",
            ),
            "SELECT 1 FROM orders WHERE (EXISTS(SELECT 1 FROM (SELECT l_order FROM order_lines GROUP BY "
            "l_order) AS _in_subquery WHERE _in_subquery.l_order = o_id) OR o_total > 1)",
        )

    def test_other_shapes_are_left_alone(self):
        for query in (
            "SELECT 1 FROM orders WHERE o_id IN (SELECT l_order FROM order_lines)",
            "SELECT 1 FROM orders WHERE o_id NOT IN (SELECT l_order FROM order_lines GROUP BY l_order)",
            "SELECT 1 FROM orders WHERE NOT (o_id IN (SELECT l_order FROM order_lines GROUP BY l_order))",
            "SELECT 1 FROM orders WHERE o_id IN (1, 2)",
            "SELECT CASE WHEN o_id IN (SELECT l_order FROM order_lines GROUP BY l_order) THEN 1 END FROM orders",
            "SELECT o_id IN (SELECT l_order FROM order_lines GROUP BY l_order) FROM orders",
            "SELECT 1 FROM orders WHERE o_id IN (SELECT l_order, l_qty FROM order_lines GROUP BY l_order, l_qty)",
            "SELECT 1 FROM orders WHERE o_id IN (SELECT SUM(l_qty) FROM order_lines GROUP BY l_order)",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    sql(in_aggregate_subquery_to_exists, query),
                    sqlglot.parse_one(query, read="postgres").sql("postgres"),
                )

    def test_copy_and_root(self):
        tree = sqlglot.parse_one(self.QUERY, read="postgres")
        in_aggregate_subquery_to_exists(tree)
        self.assertIsNotNone(tree.find(exp.In))
        root = sqlglot.parse_one(
            "a IN (SELECT l_order FROM order_lines GROUP BY l_order)", read="postgres"
        )
        self.assertIsInstance(in_aggregate_subquery_to_exists(root), exp.In)


class TestDecorrelateSubqueries(unittest.TestCase):
    def rewrite(self, query):
        return sql(decorrelate_subqueries, query, schema=SCHEMA, dialect="postgres")

    def test_scalar_subquery_in_having_becomes_a_cross_join(self):
        self.assertEqual(
            self.rewrite(
                "SELECT i_supplier, SUM(i_qty) AS v FROM items GROUP BY i_supplier "
                "HAVING SUM(i_qty) > (SELECT SUM(i_qty) * 0.3 FROM items)"
            ),
            "SELECT items.i_supplier AS i_supplier, SUM(items.i_qty) AS v FROM items AS items "
            "CROSS JOIN (SELECT SUM(items.i_qty) * 0.3 AS _col_0 FROM items AS items) AS _u_0 "
            "GROUP BY items.i_supplier HAVING SUM(items.i_qty) > MAX(_u_0._col_0)",
        )

    def hoist(self, query):
        return sql(
            decorrelate_subqueries, query, schema=SCHEMA, dialect="postgres", scalar_operands=True
        )

    def test_grouped_scalar_subquery_in_having_stays_by_default(self):
        query = (
            "SELECT i_supplier FROM items GROUP BY i_supplier HAVING SUM(i_qty) > 0.5 * "
            "(SELECT SUM(i_qty) FROM items WHERE i_supplier = 10 GROUP BY i_supplier)"
        )
        self.assertNotIn("CROSS JOIN", self.rewrite(query))
        self.assertEqual(
            self.hoist(query),
            "SELECT items.i_supplier AS i_supplier FROM items AS items CROSS JOIN "
            "(SELECT MAX(_q._col_0) AS _col_0 FROM (SELECT SUM(items.i_qty) AS _col_0 FROM items AS items "
            "WHERE items.i_supplier = 10 GROUP BY items.i_supplier) AS _q) AS _u_1 "
            "GROUP BY items.i_supplier HAVING SUM(items.i_qty) > 0.5 * MAX(_u_1._col_0)",
        )

    def test_star_scalar_subquery_of_a_one_column_cte_is_named(self):
        self.assertEqual(
            self.hoist(
                "WITH top AS (SELECT MAX(i_qty) AS top_qty FROM items) "
                "SELECT i_supplier FROM items GROUP BY i_supplier HAVING SUM(i_qty) > (95 / 100.0) * (SELECT * FROM top)"
            ),
            "WITH top AS (SELECT MAX(items.i_qty) AS top_qty FROM items AS items) "
            "SELECT items.i_supplier AS i_supplier FROM items AS items CROSS JOIN "
            "(SELECT MAX(_q.top_qty) AS top_qty FROM (SELECT * FROM top AS top) AS _q) AS _u_1 "
            "GROUP BY items.i_supplier HAVING SUM(items.i_qty) > (95 / 100.0) * MAX(_u_1.top_qty)",
        )

    def test_scalar_subquery_in_where_is_read_as_a_plain_column(self):
        rewritten = self.hoist(
            "SELECT i_id FROM items WHERE i_qty > 2 * (SELECT i_qty FROM items ORDER BY i_qty LIMIT 1)"
        )
        self.assertIn(
            "CROSS JOIN (SELECT MAX(_q.i_qty) AS i_qty FROM (SELECT items.i_qty AS i_qty", rewritten
        )
        self.assertTrue(rewritten.endswith("WHERE items.i_qty > 2 * _u_1.i_qty"))

    def test_scalar_subqueries_that_cannot_be_one_row_joins_are_left_in_place(self):
        for query in (
            "SELECT o_id FROM orders WHERE o_total > (SELECT l_qty FROM order_lines WHERE l_order = o_id LIMIT 1)",
            "SELECT i_supplier FROM items GROUP BY i_supplier HAVING SUM(i_qty * (SELECT MAX(l_qty) FROM order_lines "
            "GROUP BY l_order LIMIT 1)) > 1",
            "SELECT i_id, (SELECT l_qty FROM order_lines LIMIT 1) AS q FROM items",
            "SELECT * FROM items WHERE i_qty > (SELECT l_qty FROM order_lines ORDER BY l_qty LIMIT 1)",
            "SELECT items.* FROM items WHERE i_qty > (SELECT l_qty FROM order_lines ORDER BY l_qty LIMIT 1)",
            "SELECT i_id FROM items WHERE i_qty IN (SELECT l_qty FROM order_lines LIMIT 3)",
            "SELECT i_id FROM items WHERE i_qty > (SELECT l_qty FROM order_lines)",
            "SELECT i_id FROM items WHERE i_qty > (SELECT l_qty FROM order_lines LIMIT 2)",
            "SELECT i_id FROM items WHERE i_qty > (SELECT SUM(l_qty) FROM order_lines GROUP BY l_order)",
            "SELECT i_id FROM items WHERE i_qty > (SELECT SUM(l_qty) FROM order_lines WHERE l_order > 1 GROUP BY l_order)",
            "WITH m AS (SELECT l_qty FROM order_lines) SELECT i_id FROM items WHERE i_qty > (SELECT * FROM m)",
            "SELECT i_id FROM items WHERE i_qty > (SELECT SUM(l_qty) OVER () FROM order_lines)",
            "SELECT i_id FROM items WHERE i_qty > (SELECT SUM(l_qty) FROM order_lines WHERE l_order = 1 "
            "GROUP BY ROLLUP (l_order))",
            "SELECT i_id FROM items WHERE i_qty > (SELECT SUM(l_qty) FROM order_lines WHERE l_order = 1 "
            "GROUP BY CUBE (l_order))",
            "SELECT i_id FROM items WHERE i_qty > (SELECT l_qty, l_order FROM order_lines LIMIT 1)",
        ):
            with self.subTest(query=query):
                self.assertNotIn("CROSS JOIN", self.hoist(query))

    def test_comma_joins_become_cross_joins_so_the_left_join_binds_correctly(self):
        rewritten = self.rewrite(
            "SELECT o_customer FROM orders, suppliers WHERE o_id = s_id AND o_id IN "
            "(SELECT l_order FROM order_lines GROUP BY l_order HAVING SUM(l_qty) > 5)"
        )
        self.assertIn(
            "FROM orders AS orders CROSS JOIN suppliers AS suppliers LEFT JOIN (", rewritten
        )
        self.assertNotIn(" IN (", rewritten)

    def test_selects_without_subqueries_keep_their_comma_joins(self):
        self.assertEqual(
            self.rewrite("SELECT o_customer FROM orders, suppliers WHERE o_id = s_id"),
            "SELECT orders.o_customer AS o_customer FROM orders AS orders, suppliers AS suppliers "
            "WHERE orders.o_id = suppliers.s_id",
        )

    def test_correlated_scalar_subquery_becomes_a_left_join(self):
        rewritten = self.rewrite(
            "SELECT o_id FROM orders WHERE o_total > (SELECT 0.5 * SUM(l_qty) FROM order_lines WHERE l_order = o_id)"
        )
        self.assertIn("LEFT JOIN (SELECT 0.5 * SUM(order_lines.l_qty) AS _col_0", rewritten)
        self.assertIn("GROUP BY order_lines.l_order) AS _u_0 ON _u_0._u_1 = orders.o_id", rewritten)

    def test_non_equality_correlation_is_left_in_place(self):
        query = (
            "SELECT o_id FROM orders WHERE EXISTS(SELECT 1 FROM order_lines "
            "WHERE l_order = o_id AND l_qty <> o_total)"
        )
        rewritten = self.rewrite(query)
        self.assertIn('EXISTS(SELECT 1 AS "1" FROM order_lines AS order_lines WHERE', rewritten)
        self.assertNotIn("ARRAY", rewritten)
        self.assertNotIn("_u_", rewritten)

    def test_not_in_is_left_in_place(self):
        rewritten = self.rewrite(
            "SELECT i_id FROM items WHERE i_supplier NOT IN (SELECT s_id FROM suppliers)"
        )
        self.assertIn(
            "NOT items.i_supplier IN (SELECT suppliers.s_id AS s_id FROM suppliers AS suppliers)",
            rewritten,
        )

    def test_does_not_mutate_the_input(self):
        tree = sqlglot.parse_one(
            "SELECT o_id FROM orders WHERE o_id IN (SELECT l_order FROM order_lines GROUP BY l_order)",
            read="postgres",
        )
        before = tree.sql("postgres")
        decorrelate_subqueries(tree, SCHEMA, "postgres")
        self.assertEqual(tree.sql("postgres"), before)


def at_most_one(value, concat=True):
    """The value of a scalar subquery that raises when the group has several rows."""
    message = (
        "CONCAT('scalar subquery returned ', CAST(COUNT(*) AS TEXT), ' rows')"
        if concat
        else "'scalar subquery returned ' || CAST(COUNT(*) AS TEXT) || ' rows'"
    )
    return f"CASE WHEN CAST(CASE WHEN COUNT(*) > 1 THEN {message} ELSE '0' END AS INT) = 0 THEN MAX({value}) END"


class TestAggregateCorrelatedScalarSubqueries(unittest.TestCase):
    def test_correlated_value_subqueries_are_wrapped_in_max(self):
        self.assertEqual(
            sql(
                aggregate_correlated_scalar_subqueries,
                "SELECT (SELECT Value FROM Audit WHERE DataSet = 'x' AND BatchID = a.BatchID), "
                "(SELECT Value + 1 AS v FROM Audit AS z JOIN W ON z.k = W.k WHERE W.b = a.b) "
                "FROM Audit AS a WHERE (SELECT Date FROM Audit WHERE BatchID = a.BatchID) < 3",
            ),
            f"SELECT (SELECT {at_most_one('Value', False)} FROM Audit WHERE DataSet = 'x' AND BatchID = a.BatchID), "
            f"(SELECT {at_most_one('Value + 1', False)} AS v FROM Audit AS z JOIN W ON z.k = W.k WHERE W.b = a.b) "
            f"FROM Audit AS a WHERE (SELECT {at_most_one('Date', False)} FROM Audit WHERE BatchID = a.BatchID) < 3",
        )

    def test_every_other_subquery_is_left_alone(self):
        query = (
            "SELECT (SELECT Value FROM Audit WHERE DataSet = 'x'), "
            "(SELECT SUM(Value) FROM Audit WHERE BatchID = a.BatchID), "
            "(SELECT Value FROM Audit WHERE BatchID = a.BatchID LIMIT 1), "
            "(SELECT DISTINCT Value FROM Audit WHERE BatchID = a.BatchID), "
            "(SELECT Value FROM Audit WHERE BatchID = a.BatchID GROUP BY Value), "
            "(SELECT Value, Date FROM Audit WHERE BatchID = a.BatchID), "
            "(SELECT * FROM Audit WHERE BatchID = a.BatchID), "
            "(SELECT SUM(Value) OVER () FROM Audit WHERE BatchID = a.BatchID), "
            "(SELECT Value FROM Audit WHERE BatchID = a.BatchID AND DataSet = "
            "(SELECT DataSet FROM Audit AS b WHERE b.k = 1)) "
            "FROM Audit AS a "
            "JOIN (SELECT Value FROM Audit WHERE BatchID = a.BatchID) AS j ON TRUE "
            "WHERE a.Value IN (SELECT Value FROM Audit WHERE BatchID = a.BatchID) "
            "AND EXISTS (SELECT Value FROM Audit WHERE BatchID = a.BatchID)"
        )
        self.assertEqual(
            sql(aggregate_correlated_scalar_subqueries, query),
            sqlglot.parse_one(query, read="postgres").sql("postgres"),
        )

    def test_unqualified_correlation_is_not_detected(self):
        query = "SELECT (SELECT Value FROM Audit WHERE BatchID = BatchID2) FROM a"
        self.assertEqual(
            sql(aggregate_correlated_scalar_subqueries, query),
            sqlglot.parse_one(query, read="postgres").sql("postgres"),
        )

    def test_copy_flag_and_idempotence(self):
        tree = sqlglot.parse_one("SELECT (SELECT v FROM t WHERE t.k = o.k) FROM o", read="postgres")
        once = aggregate_correlated_scalar_subqueries(tree)
        self.assertEqual(tree.sql(), "SELECT (SELECT v FROM t WHERE t.k = o.k) FROM o")
        self.assertEqual(
            aggregate_correlated_scalar_subqueries(once).sql(),
            f"SELECT (SELECT {at_most_one('v')} FROM t WHERE t.k = o.k) FROM o",
        )
        aggregate_correlated_scalar_subqueries(tree, copy=False)
        self.assertEqual(tree.sql(), once.sql())


class TestDecorrelateAggregateScalarSubqueries(unittest.TestCase):
    def test_a_rewrite_rechecks_only_the_query_block_it_changed(self):
        arm = (
            "SELECT a.k, (SELECT MAX(t.v) FROM t WHERE t.k = a.k) AS v, "
            "(SELECT MAX(u.v) FROM u WHERE u.k = a.k LIMIT 1) AS w FROM a"
        )

        def attempts(arms):
            tree = sqlglot.parse_one(
                f"SELECT q.k FROM ({' UNION ALL '.join([arm] * arms)}) AS q", read="postgres"
            )
            with mock.patch(
                "sqlglot.benchbox.subqueries._decorrelate_one", wraps=_decorrelate_one
            ) as attempt:
                rewritten = decorrelate_aggregate_scalar_subqueries(tree)
            self.assertEqual(rewritten.sql().count("LEFT JOIN"), 2 * arms)
            return attempt.call_count

        self.assertLessEqual(attempts(20), 2 * attempts(10))

    def rewrite_within(self, attempts, query):
        calls = 0

        def attempt(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls > attempts:
                raise AssertionError(f"more than {attempts} rewrite attempts")
            return _decorrelate_one(*args, **kwargs)

        tree = sqlglot.parse_one(query, read="postgres")
        with mock.patch("sqlglot.benchbox.subqueries._decorrelate_one", side_effect=attempt):
            return tree, decorrelate_aggregate_scalar_subqueries(tree, copy=False)

    def test_filters_on_many_sibling_subqueries_do_not_multiply(self):
        filters = [
            f"o.v{i} < (SELECT MAX(t.v) FROM t WHERE t.k = o.k AND t.f = {i})" for i in range(5)
        ]
        tree, rewritten = self.rewrite_within(
            2500, f"SELECT o.k FROM o WHERE o.f = 1 AND {' AND '.join(filters)}"
        )
        self.assertIs(rewritten, tree)
        self.assertEqual(
            [join.alias_or_name for join in rewritten.args["joins"]], [f"__d{i}" for i in range(5)]
        )
        self.assertEqual(
            rewritten.args["where"].sql(),
            "WHERE o.f = 1 AND " + " AND ".join(f"o.v{i} < __d{4 - i}.v" for i in range(5)),
        )
        self.assertEqual(
            rewritten.sql().count("(SELECT DISTINCT o.k AS k0 FROM o WHERE o.f = 1)"), 5
        )

    def test_values_that_may_raise_are_left_alone_when_a_filter_is_not_applied(self):
        filters = [
            f"o.v{i} < (SELECT MAX(CAST(t.v AS INT)) FROM t WHERE t.k = o.k AND t.f = {i})"
            for i in range(5)
        ]
        query = f"SELECT o.k FROM o WHERE {' AND '.join(filters)}"
        _, rewritten = self.rewrite_within(2500, query)
        self.assertEqual(rewritten.sql(), sqlglot.parse_one(query, read="postgres").sql())

    def test_keys_that_a_filter_left_out_may_reject_are_left_alone(self):
        filters = [f"o.a > (SELECT MIN(t.v) FROM t{i} AS t WHERE t.id = o.id)" for i in range(4)]
        filters.append("o.b >= (SELECT MAX(t.v) FROM t0 AS t WHERE t.k = o.k)")
        query = f"SELECT o.id FROM o WHERE {' AND '.join(filters)}"
        _, rewritten = self.rewrite_within(2500, query)
        self.assertEqual(rewritten.sql(), sqlglot.parse_one(query, read="postgres").sql())

    def test_inequality_correlation_becomes_a_grouped_left_join(self):
        self.assertEqual(
            sql(
                decorrelate_aggregate_scalar_subqueries,
                "SELECT a.k, (SELECT COUNT(*) FROM t WHERE t.k <= a.k AND t.f = 1) FROM a",
            ),
            "SELECT a.k, __d0.v FROM a LEFT JOIN (SELECT __k.k0, COUNT(__s.__m) AS v FROM "
            "(SELECT DISTINCT a.k AS k0 FROM a) AS __k LEFT JOIN "
            "(SELECT TRUE AS __m, t.k AS c0 FROM t WHERE t.f = 1) AS __s ON __s.c0 <= __k.k0 "
            "GROUP BY __k.k0) AS __d0 ON (a.k IS NOT DISTINCT FROM __d0.k0)",
        )

    def test_subquery_in_a_join_condition_joins_before_that_join(self):
        self.assertEqual(
            sql(
                decorrelate_aggregate_scalar_subqueries,
                "SELECT a.k FROM a JOIN c ON c.k = a.k AND c.d <= "
                "(SELECT MAX(x.d) FROM x WHERE x.k = a.k)",
            ),
            "SELECT a.k FROM a LEFT JOIN (SELECT __k.k0, "
            "MAX(CASE WHEN __s.__m IS NULL THEN NULL ELSE __s.c1 END) AS v FROM "
            "(SELECT DISTINCT a.k AS k0 FROM a JOIN c ON c.k = a.k) AS __k LEFT JOIN "
            "(SELECT TRUE AS __m, x.k AS c0, x.d AS c1 FROM x) AS __s ON __s.c0 = __k.k0 "
            "GROUP BY __k.k0) AS __d0 ON (a.k IS NOT DISTINCT FROM __d0.k0) "
            "JOIN c ON c.k = a.k AND c.d <= __d0.v",
        )

    def test_shapes_outside_the_contract_are_left_alone(self):
        query = (
            "SELECT (SELECT SUM(v) FROM t WHERE t.k = a.k GROUP BY t.k), "
            "(SELECT SUM(v) FROM t WHERE t.k = a.k LIMIT 1), "
            "(SELECT v FROM t WHERE t.k = a.k), (SELECT SUM(v) FROM t WHERE k = 1), "
            "(SELECT SUM(v) FROM t WHERE t.k = a.k) FROM a GROUP BY a.k"
        )
        self.assertEqual(
            sql(decorrelate_aggregate_scalar_subqueries, query),
            sqlglot.parse_one(query, read="postgres").sql("postgres"),
        )

    def test_copy_flag(self):
        tree = sqlglot.parse_one("SELECT (SELECT SUM(v) FROM t WHERE t.k = a.k) FROM a")
        before = tree.sql()
        decorrelate_aggregate_scalar_subqueries(tree)
        self.assertEqual(tree.sql(), before)
        decorrelate_aggregate_scalar_subqueries(tree, copy=False)
        self.assertNotEqual(tree.sql(), before)


if __name__ == "__main__":
    unittest.main()
