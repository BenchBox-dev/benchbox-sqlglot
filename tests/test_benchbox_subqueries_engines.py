"""Execute the subquery rewrites on real engines and compare their rows with the original query.

Run by the ``in-process`` and ``postgres`` jobs of ``benchbox-engines.yml``; each class skips when its
engine is not available.
"""

import importlib
import unittest
import uuid
from decimal import Decimal

import sqlglot
from sqlglot.benchbox.subqueries import (
    decorrelate_aggregate_scalar_subqueries,
    decorrelate_subqueries,
    in_aggregate_subquery_to_exists,
    not_in_subquery_to_not_exists,
)
from tests import engines
from tests.engines import requires_engine

TABLES = {
    "items": (
        {"i_id": "int", "i_supplier": "int", "i_qty": "int", "i_name": "text"},
        [
            (1, 10, 5, "forest oak"),
            (2, 10, 40, "forest pine"),
            (3, 20, 7, "desert"),
            (4, 30, 3, "forest elm"),
            (5, 40, 9, "marsh"),
        ],
    ),
    "suppliers": (
        {"s_id": "int", "s_region": "text", "s_comment": "text"},
        [
            (10, "north", "fine"),
            (20, "north", "bad service"),
            (30, "south", "fine"),
            (40, "south", "very bad"),
            (50, "north", "fine"),
        ],
    ),
    "shipments": (
        {"h_item": "int", "h_supplier": "int", "h_qty": "int"},
        [
            (1, 10, 4),
            (1, 10, 2),
            (2, 10, 30),
            (2, 10, 50),
            (3, 20, 3),
            (4, 30, 1),
            (4, 30, 1),
            (5, 40, 9),
            (5, 50, 100),
        ],
    ),
    "orders": (
        {"o_id": "int", "o_customer": "text", "o_total": "int"},
        [(1, "ann", 100), (2, "bob", 50), (3, "cy", 75), (4, "dee", 20)],
    ),
    "order_lines": (
        {"l_order": "int", "l_qty": "int"},
        [(1, 3), (1, 4), (2, 1), (3, 6), (3, 1), (4, 2), (4, 2)],
    ),
}
SCHEMA = {name: columns for name, (columns, _) in TABLES.items()}
NON_NULL = ["i_supplier", "s_id", "o_id", "l_order"]

QUERIES = {
    "having_scalar": (
        "SELECT i_supplier, SUM(i_qty) AS v FROM items, suppliers WHERE i_supplier = s_id "
        "GROUP BY i_supplier HAVING SUM(i_qty) > (SELECT SUM(i_qty) * 0.3 FROM items, suppliers "
        "WHERE i_supplier = s_id AND s_region = 'north')"
    ),
    "having_grouped_scalar": (
        "SELECT i_supplier, SUM(i_qty) AS v FROM items GROUP BY i_supplier HAVING SUM(i_qty) > 0.5 * "
        "(SELECT SUM(i_qty) FROM items WHERE i_supplier = 10 GROUP BY i_supplier)"
    ),
    "where_cte_scalar": (
        "WITH top AS (SELECT MAX(i_qty) AS top_qty FROM items) "
        "SELECT i_id FROM items WHERE i_qty > 0.5 * (SELECT * FROM top)"
    ),
    "where_empty_scalar": "SELECT i_id FROM items WHERE i_qty > 1 + (SELECT i_qty FROM items WHERE i_id = 99 LIMIT 1)",
    "not_in": (
        "SELECT i_id FROM items WHERE i_qty > 1 AND i_supplier NOT IN "
        "(SELECT s_id FROM suppliers WHERE s_comment LIKE '%bad%')"
    ),
    "in_having": (
        "SELECT o_customer, o_total FROM orders, suppliers WHERE o_id = s_id / 10 AND o_id IN "
        "(SELECT l_order FROM order_lines GROUP BY l_order HAVING SUM(l_qty) > 2) "
        "UNION ALL SELECT o_customer, o_total FROM orders WHERE o_id IN "
        "(SELECT l_order FROM order_lines GROUP BY l_order HAVING SUM(l_qty) > 4)"
    ),
    "nested_correlated": (
        "SELECT s_id FROM suppliers WHERE s_id IN (SELECT h1.h_supplier FROM shipments AS h1 WHERE h1.h_item IN "
        "(SELECT i_id FROM items WHERE i_name LIKE 'forest%') AND h1.h_qty > "
        "(SELECT 0.5 * SUM(h2.h_qty) FROM shipments AS h2 "
        "WHERE h2.h_item = h1.h_item AND h2.h_supplier = h1.h_supplier))"
    ),
    "correlated_scalar": (
        "SELECT o_id FROM orders WHERE o_total > (SELECT 10 * SUM(l_qty) FROM order_lines WHERE l_order = o_id)"
    ),
    "correlated_exists_with_inequality": (
        "SELECT o_id FROM orders WHERE EXISTS(SELECT 1 FROM order_lines WHERE l_order = o_id AND l_qty <> o_id)"
    ),
}


def values(rows):
    return sorted(
        (
            tuple(
                float(v) if isinstance(v, (Decimal, float)) and not isinstance(v, bool) else v
                for v in row
            )
            for row in rows
        ),
        key=repr,
    )


def literal(value):
    return "NULL" if value is None else repr(value) if isinstance(value, str) else str(value)


class SubqueriesOnEngine:
    ENGINE = ""
    DIALECT = ""
    PREFIX = "CREATE TEMPORARY VIEW"

    def setUp(self):
        self.suffix = uuid.uuid4().hex[:8]
        self.connection = engines.connect(self.ENGINE)
        self.names = {name: f"{name}_{self.suffix}" for name in TABLES}
        for name, (columns, rows) in TABLES.items():
            select = " UNION ALL ".join(
                "SELECT "
                + ", ".join(
                    f"CAST({literal(value)} AS {'INT' if kind == 'int' else 'VARCHAR(40)'}) AS {column}"
                    for (column, kind), value in zip(columns.items(), row)
                )
                for row in rows
            )
            self.connection.execute(f"{self.PREFIX} {self.names[name]} AS {select}")

    def tearDown(self):
        self.connection.close()

    def parse(self, query):
        tree = sqlglot.parse_one(query, read=self.DIALECT)
        for table in tree.find_all(sqlglot.exp.Table):
            if table.name in self.names:
                table.set("this", sqlglot.exp.to_identifier(self.names[table.name]))
        return tree

    def schema(self):
        return {self.names[name]: columns for name, columns in SCHEMA.items()}

    def rows(self, sql):
        return values(self.connection.execute(sql))

    def assert_equivalent(self, name, rewrite):
        tree = self.parse(QUERIES[name])
        original = tree.sql(self.DIALECT)
        rewritten = rewrite(tree).sql(self.DIALECT)
        self.assertNotEqual(rewritten, original)
        expected = self.rows(original)
        self.assertTrue(expected)
        self.assertEqual(self.rows(rewritten), expected)
        return rewritten

    def decorrelate(self, tree):
        return decorrelate_subqueries(tree, self.schema(), self.DIALECT)

    def test_decorrelated_having_scalar(self):
        rewritten = self.assert_equivalent("having_scalar", self.decorrelate)
        self.assertIn("CROSS JOIN", rewritten)

    def hoist(self, tree):
        return decorrelate_subqueries(tree, self.schema(), self.DIALECT, scalar_operands=True)

    def test_grouped_scalar_in_having_is_a_one_row_cross_join(self):
        rewritten = self.assert_equivalent("having_grouped_scalar", self.hoist)
        self.assertIn("CROSS JOIN", rewritten)
        self.assertNotIn("0.5 * (SELECT", rewritten)

    def test_cte_star_scalar_in_where_is_a_one_row_cross_join(self):
        rewritten = self.assert_equivalent("where_cte_scalar", self.hoist)
        self.assertIn("CROSS JOIN", rewritten)

    def test_scalar_without_rows_filters_every_row_as_a_null_does(self):
        tree = self.parse(QUERIES["where_empty_scalar"])
        original = tree.sql(self.DIALECT)
        rewritten = self.hoist(tree).sql(self.DIALECT)
        self.assertIn("CROSS JOIN", rewritten)
        self.assertEqual(self.rows(original), [])
        self.assertEqual(self.rows(rewritten), [])

    def test_decorrelated_in_having_with_comma_joins(self):
        rewritten = self.assert_equivalent("in_having", self.decorrelate)
        self.assertIn("LEFT JOIN", rewritten)

    def test_decorrelated_nested_correlated(self):
        rewritten = self.assert_equivalent("nested_correlated", self.decorrelate)
        self.assertIn("LEFT JOIN", rewritten)

    def test_decorrelated_correlated_scalar(self):
        self.assert_equivalent("correlated_scalar", self.decorrelate)

    def test_decorrelation_leaves_inequality_correlation_correct(self):
        tree = self.parse(QUERIES["correlated_exists_with_inequality"])
        original = tree.sql(self.DIALECT)
        rewritten = self.decorrelate(tree).sql(self.DIALECT)
        self.assertNotIn("ARRAY", rewritten)
        self.assertEqual(self.rows(rewritten), self.rows(original))

    def test_not_in_to_not_exists(self):
        rewritten = self.assert_equivalent(
            "not_in",
            lambda tree: not_in_subquery_to_not_exists(tree, NON_NULL),
        )
        self.assertIn("NOT EXISTS", rewritten)

    def test_in_aggregate_to_exists(self):
        rewritten = self.assert_equivalent("in_having", in_aggregate_subquery_to_exists)
        self.assertIn("EXISTS", rewritten)


@requires_engine("postgres")
class TestOnPostgres(SubqueriesOnEngine, unittest.TestCase):
    ENGINE = "postgres"
    DIALECT = "postgres"
    PREFIX = "CREATE TEMPORARY VIEW"


@requires_engine("duckdb")
class TestOnDuckDB(SubqueriesOnEngine, unittest.TestCase):
    ENGINE = "duckdb"
    DIALECT = "duckdb"


@requires_engine("datafusion")
class TestOnDataFusion(SubqueriesOnEngine, unittest.TestCase):
    ENGINE = "datafusion"
    DIALECT = "datafusion"
    PREFIX = "CREATE VIEW"


@requires_engine("pyspark")
class TestOnPySpark(SubqueriesOnEngine, unittest.TestCase):
    ENGINE = "pyspark"
    DIALECT = "spark"


EQUAL_KEY_TABLES = {
    "facts": (
        ("id", "k", "g"),
        ("int", "int", "int"),
        [(1, 1, 1), (2, None, 1), (3, 2, None), (4, 3, 1), (5, 1, 2)],
    ),
    "dims": (
        ("k", "g", "v"),
        ("int", "int", "int"),
        [(1, 1, 10), (1, 1, 20), (None, 1, 99), (3, 1, None), (2, None, 7)],
    ),
}
MATCH = "FROM dims AS d WHERE d.k = f.k"
PLAIN_VALUES = (
    "MAX(d.v)",
    "MIN(d.v)",
    "SUM(d.v)",
    "AVG(d.v)",
    "CAST(MAX(d.v) AS BIGINT)",
    "CASE WHEN COUNT(*) < 9 THEN MAX(d.v) END",
)
NULL_SAFE_VALUES = (
    "COUNT(*)",
    "COUNT(d.v)",
    "COALESCE(MAX(d.v), -1)",
    "CASE WHEN COUNT(*) > 0 THEN MAX(d.v) ELSE -1 END",
    "CASE WHEN COUNT(*) = 0 THEN COUNT(*) END",
)
OUTER_USES = (
    "SELECT f.id, {0} AS x FROM facts AS f",
    "SELECT f.id, COALESCE({0}, -5) AS x FROM facts AS f",
    "SELECT f.id, NOT ({0} > 15) AS x FROM facts AS f",
    "SELECT f.id, {0} IS NULL AS x FROM facts AS f",
    "SELECT f.id FROM facts AS f WHERE NOT ({0} > 15)",
    "SELECT f.id FROM facts AS f WHERE {0} IS NULL",
)
PLAIN_CORRELATIONS = ("d.k = f.k", "d.k <= f.k", "d.k > f.k", "d.k <> f.k", "f.k = d.k")
NULL_SAFE_CORRELATIONS = (
    "d.k IS NOT DISTINCT FROM f.k",
    "(d.k = f.k OR f.k IS NULL)",
    "COALESCE(f.k, 1) = d.k",
)


class EqualKeysOnEngine:
    ENGINE = ""
    DIALECT = ""

    def setUp(self):
        suffix = uuid.uuid4().hex[:8]
        self.connection = engines.connect(self.ENGINE)
        self.names = {name: f"{name}_{suffix}" for name in EQUAL_KEY_TABLES}
        for name, (columns, kinds, rows) in EQUAL_KEY_TABLES.items():
            select = " UNION ALL ".join(
                "SELECT "
                + ", ".join(
                    f"CAST({literal(v)} AS {k}) AS {c}" for c, k, v in zip(columns, kinds, row)
                )
                for row in rows
            )
            self.connection.execute(f"CREATE TEMPORARY VIEW {self.names[name]} AS {select}")

    def tearDown(self):
        self.connection.close()

    def check(self, query, null_safe_joins, plain_joins):
        tree = sqlglot.parse_one(query, read=self.DIALECT)
        for table in tree.find_all(sqlglot.exp.Table):
            table.set("this", sqlglot.exp.to_identifier(self.names.get(table.name, table.name)))
        rewritten = decorrelate_aggregate_scalar_subqueries(tree, equal_keys=True)
        attached = [
            join.args["on"]
            for join in rewritten.find_all(sqlglot.exp.Join)
            if join.this.alias_or_name.startswith("__d")
        ]
        self.assertEqual(
            sum(len(list(on.find_all(sqlglot.exp.NullSafeEQ))) for on in attached),
            null_safe_joins,
            query,
        )
        self.assertEqual(
            sum(len(list(on.find_all(sqlglot.exp.EQ))) for on in attached), plain_joins, query
        )
        expected = values(self.connection.execute(tree.sql(self.DIALECT)))
        result = self.outcome(rewritten.sql(self.DIALECT))
        if self.ENGINE == "duckdb" and result == "NotImplementedException":
            default = decorrelate_aggregate_scalar_subqueries(tree).sql(self.DIALECT)
            self.assertEqual(self.outcome(default), result, query)
            return
        self.assertEqual(result, expected, query)

    def test_values_that_are_null_over_no_rows_join_on_equality(self):
        for value in PLAIN_VALUES:
            for use in OUTER_USES:
                self.check(use.format(f"(SELECT {value} {MATCH})"), 0, 1)

    def test_counts_and_values_with_a_default_stay_null_safe(self):
        for value in NULL_SAFE_VALUES:
            for use in OUTER_USES:
                self.check(use.format(f"(SELECT {value} {MATCH})"), 1, 0)

    def test_only_a_key_compared_directly_joins_on_equality(self):
        for correlations, joins in ((PLAIN_CORRELATIONS, (0, 1)), (NULL_SAFE_CORRELATIONS, (1, 0))):
            for correlation in correlations:
                for use in OUTER_USES:
                    self.check(
                        use.format(f"(SELECT MAX(d.v) FROM dims AS d WHERE {correlation})"), *joins
                    )

    def test_each_key_is_decided_alone(self):
        for use in OUTER_USES:
            self.check(
                use.format("(SELECT MAX(d.v) FROM dims AS d WHERE d.k = f.k AND d.g = f.g)"), 0, 2
            )
            self.check(
                use.format(
                    "(SELECT MAX(d.v) FROM dims AS d WHERE d.k = f.k AND d.g IS NOT DISTINCT FROM f.g)"
                ),
                1,
                1,
            )

    def test_a_key_compared_with_all_stays_null_safe(self):
        arrays = f"arrays_{self.names['facts']}"
        self.connection.execute(
            f"CREATE TEMPORARY VIEW {arrays} AS SELECT 10 AS v, {self.EMPTY_ARRAY} AS arr"
        )
        for use in OUTER_USES:
            self.check(
                use.format(f"(SELECT MAX(d.v) FROM {arrays} AS d WHERE f.k <> ALL(d.arr))"), 1, 0
            )

    def outcome(self, sql):
        engine_error = importlib.import_module(
            "psycopg" if self.ENGINE == "postgres" else self.ENGINE
        ).Error
        try:
            return values(self.connection.execute(sql))
        except engine_error as error:
            return type(error).__name__

    def test_sibling_filters_past_the_growth_limit_fail_or_succeed_as_by_default(self):
        flag, owners = self.names["facts"], f"owners_{self.names['facts']}"
        self.connection.execute(
            f"CREATE TEMPORARY VIEW {owners} AS "
            "SELECT 1 AS id, CAST('1' AS VARCHAR(5)) AS code UNION ALL SELECT 2, '3' UNION ALL SELECT 9, 'x'"
        )
        siblings = " AND ".join(
            f"(SELECT MAX(d.v) FROM {self.names['dims']} AS d WHERE d.k = o.code) > {floor}"
            for floor in range(5)
        )
        query = (
            f"SELECT o.id FROM {owners} AS o WHERE "
            f"(SELECT MAX(f.k) FROM {flag} AS f WHERE f.id = o.id) > 0 AND {siblings}"
        )
        default = decorrelate_aggregate_scalar_subqueries(
            sqlglot.parse_one(query, read=self.DIALECT)
        )
        equal = decorrelate_aggregate_scalar_subqueries(
            sqlglot.parse_one(query, read=self.DIALECT), equal_keys=True
        )
        self.assertEqual(
            self.outcome(equal.sql(self.DIALECT)), self.outcome(default.sql(self.DIALECT))
        )
        for on in [
            j.args["on"]
            for j in equal.find_all(sqlglot.exp.Join)
            if j.this.alias_or_name.startswith("__d")
        ]:
            for comparison in list(on.find_all(sqlglot.exp.EQ)):
                comparison.replace(
                    sqlglot.exp.NullSafeEQ(this=comparison.this, expression=comparison.expression)
                )
        self.assertEqual(equal.sql(self.DIALECT), default.sql(self.DIALECT))


@requires_engine("duckdb")
class TestRewriteBudgetOnDuckDB(unittest.TestCase):
    """Statements too large to copy sibling filters for, over a key only those filters keep out."""

    def assert_same_rows(self, query, correlated):
        import duckdb

        tree = sqlglot.parse_one(query, read="duckdb")
        rewritten = decorrelate_aggregate_scalar_subqueries(tree).sql("duckdb")
        self.assertEqual(rewritten.count("t.k = o.k"), correlated)
        for optimizer in (True, False):
            connection = duckdb.connect()
            connection.execute(
                "CREATE TABLE o AS SELECT * FROM (VALUES (1, '1', 10, 99), (2, '2', 10, 99),"
                " (3, 'abc', -5, 99)) AS v(id, k, a, b)"
            )
            for i in range(5):
                connection.execute(
                    f"CREATE TABLE t{i} AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2), (3, 3, 3))"
                    " AS v(id, k, v)"
                )
            if not optimizer:
                connection.execute("PRAGMA disable_optimizer")
            try:
                rows = sorted(connection.execute(query).fetchall())
            except duckdb.ConversionException:
                # DuckDB 1.x can compare 'abc' in the original itself, leaving no rows to match.
                if int(duckdb.__version__.split(".")[0]) >= 2:
                    raise
            else:
                self.assertEqual(rows, [(1,), (2,)])
                self.assertEqual(sorted(connection.execute(rewritten).fetchall()), rows)
            connection.close()

    def test_sibling_filter_on_other_keys(self):
        filters = [f"o.a > (SELECT MIN(t.v) FROM t{i} AS t WHERE t.id = o.id)" for i in range(4)]
        filters.append("o.b >= (SELECT MAX(t.v) FROM t0 AS t WHERE t.k = o.k)")
        self.assert_same_rows(f"SELECT o.id FROM o WHERE {' AND '.join(filters)}", 1)

    def test_sibling_filter_that_is_a_set_operation(self):
        filters = [
            f"o.b >= (SELECT MAX(t.v) FROM t0 AS t WHERE t.k = o.k AND t.v <> {i + 3})"
            for i in range(5)
        ]
        arm = "SELECT MIN(t.v) FROM t1 AS t WHERE t.id = o.id"
        filters.insert(0, f"o.a > ({arm} UNION {arm})")
        self.assert_same_rows(f"SELECT o.id FROM o WHERE {' AND '.join(filters)}", 5)

    def test_inner_join_with_a_plain_condition_beside_a_subquery(self):
        filters = [
            f"o.b >= (SELECT MAX(t.v) FROM t0 AS t WHERE t.k = o.k AND t.v <> {i + 3})"
            for i in range(5)
        ]
        self.assert_same_rows(
            "SELECT o.id FROM o JOIN t0 AS j ON j.id = o.id AND j.v < 3"
            f" AND o.b >= (SELECT MAX(t.v) FROM t0 AS t WHERE t.k = o.k) WHERE {' AND '.join(filters)}",
            5,
        )

    def test_empty_join_respects_which_outer_rows_survive(self):
        import duckdb

        filters = [
            f"o.b >= (SELECT MAX(t.v) FROM t WHERE t.k = o.k AND t.v <> {i})" for i in range(5)
        ]
        for kind, key, expected in (("INNER", "'abc'", []), ("ANTI", "1", [(1,)])):
            query = (
                f"SELECT o.id FROM o {kind} JOIN p ON p.v = (SELECT MAX(t.v) FROM t WHERE t.k = o.k) "
                f"WHERE {' AND '.join(filters)}"
            )
            rewritten = decorrelate_aggregate_scalar_subqueries(
                sqlglot.parse_one(query, read="duckdb")
            ).sql("duckdb")
            for optimizer in (True, False):
                with self.subTest(kind=kind, optimizer=optimizer), duckdb.connect() as connection:
                    connection.execute(f"CREATE TABLE o AS SELECT 1 AS id, {key} AS k, 99 AS b")
                    connection.execute("CREATE TABLE t AS SELECT 1 AS k, 10 AS v")
                    connection.execute("CREATE TABLE p (v INT)")
                    if not optimizer:
                        connection.execute("PRAGMA disable_optimizer")
                    self.assertEqual(connection.execute(query).fetchall(), expected)
                    self.assertEqual(connection.execute(rewritten).fetchall(), expected)

    def test_inner_join_that_reads_a_subquery(self):
        filters = [f"o.b >= (SELECT MAX(t.v) FROM t{i} AS t WHERE t.k = o.k)" for i in range(5)]
        self.assert_same_rows(
            "SELECT o.id FROM o JOIN (SELECT t.id FROM t0 AS t WHERE t.id < 3) AS j ON j.id = o.id"
            f" WHERE {' AND '.join(filters)}",
            5,
        )


@requires_engine("duckdb")
class TestEqualKeysOnDuckDB(EqualKeysOnEngine, unittest.TestCase):
    ENGINE = "duckdb"
    DIALECT = "duckdb"
    EMPTY_ARRAY = "CAST([] AS INT[])"


@requires_engine("postgres")
class TestEqualKeysOnPostgres(EqualKeysOnEngine, unittest.TestCase):
    ENGINE = "postgres"
    DIALECT = "postgres"
    EMPTY_ARRAY = "CAST(ARRAY[] AS INT[])"


if __name__ == "__main__":
    unittest.main()
