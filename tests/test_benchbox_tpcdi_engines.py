"""Execute the TPC-DI rewrites and the DataFusion dialect fixes on real engines.

DuckDB is the reference: every statement is written in DuckDB SQL, run there as written, and its
rewritten or translated form is compared with that result on DataFusion (and on DuckDB for
rewrites that stay inside it). Run by the ``in-process`` job of ``benchbox-engines.yml``;
locally each class skips when its engine is not available.
"""

import datetime
import random
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.benchbox.engine_rewrites import (
    arg_extremes_to_array_agg,
    cast_compared_columns,
    databend_functions,
    exact_decimal_quotients,
    expand_star_exclude,
    ignore_nulls_to_array_agg,
    ignore_nulls_to_running_group_max,
    lowercase_identifiers,
    prejoin_distinct_range_lookups,
    range_windows_to_self_join,
    strftime_to_date_parts,
    to_timestamp_text_to_cast,
    type_placeholders,
    wide_date_types,
)
from sqlglot.benchbox.rewrites import (
    flag_comparisons_to_boolean,
    replace_cte,
    replace_table_function,
    retarget_tables,
    update_to_rebuild,
)
from sqlglot.benchbox.subqueries import (
    aggregate_correlated_scalar_subqueries,
    decorrelate_aggregate_scalar_subqueries,
)
from tests import engines
from tests.engines import requires_engine


def normalized(rows):
    """Compare dates whether the engine returned a DATE or a midnight TIMESTAMP, and floats loosely."""
    out = []
    for row in rows:
        values = []
        for value in row:
            if isinstance(value, datetime.datetime) and value.time() == datetime.time(0):
                value = value.date()
            elif isinstance(value, Decimal):
                value = float(value)
            values.append(value)
        out.append(tuple(values))
    return out


def sort_key(row):
    return tuple((value is None, str(value)) for value in row)


def run(connection, sql, dialect):
    statements = sqlglot.parse(sql, read="duckdb")
    rows = []
    for statement in statements:
        rows = connection.execute(statement.sql(dialect))
    return normalized(rows)


@requires_engine("datafusion")
@requires_engine("duckdb")
class TestDataFusionDialectAgainstDuckDB(unittest.TestCase):
    """Each query is DuckDB SQL; DataFusion runs its translation and must return the same rows."""

    SETUP = (
        "CREATE TABLE t AS SELECT * FROM (VALUES "
        "(1, 'a', 10, 'x1', 1), (2, 'a', NULL, 'x2', 2), (3, 'a', 30, 'x3', NULL), "
        "(4, 'b', NULL, 'y1', 3), (5, 'b', NULL, 'y2', 4), (6, 'b', 60, NULL, 5)) "
        "AS v(i, g, x, s, k)",
    )

    def both(self, sql):
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            for statement in self.SETUP:
                duck.execute(statement)
                fusion.execute(statement)
            expected = sorted(run(duck, sql, "duckdb"), key=sort_key)
            actual = sorted(run(fusion, sql, "datafusion"), key=sort_key)
        return expected, actual

    def assertSameRows(self, sql, expected_rows=None):
        expected, actual = self.both(sql)
        self.assertEqual(actual, expected)
        if expected_rows is not None:
            self.assertEqual(expected, sorted(expected_rows, key=sort_key))

    def test_null_safe_predicates_in_boolean_expressions(self):
        self.assertSameRows(
            "SELECT 1 IS DISTINCT FROM 2 OR 2 IS DISTINCT FROM 1, "
            "NULL IS NOT DISTINCT FROM NULL AND 1 IS NOT DISTINCT FROM 2, "
            "NULL IS DISTINCT FROM 1 AND NULL IS NOT DISTINCT FROM NULL",
            [(True, False, True)],
        )

    def test_exact_decimals_without_int128(self):
        tree = sqlglot.parse_one(
            "SELECT CAST(x / y AS DECIMAL(14, 2)) "
            "FROM (VALUES (1, 1.71, 6.00), (2, -1.71, 6.00), (3, 2.00, 6.00), "
            "(4, 1.00, 0.00), (5, NULL, 6.00), (6, 999999999.99, 2.00)) AS v(i, x, y) "
            "ORDER BY i",
            read="duckdb",
        )
        reference = exact_decimal_quotients(tree).sql(
            "duckdb", unsupported_level=sqlglot.ErrorLevel.RAISE
        )
        translated = exact_decimal_quotients(tree, decimal_scaled_integers=True).sql(
            "datafusion", unsupported_level=sqlglot.ErrorLevel.RAISE
        )
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            self.assertEqual(fusion.execute(translated), duck.execute(reference))

    def test_large_exact_decimal_division(self):
        tree = sqlglot.parse_one(
            f"SELECT CAST(CAST('{10**29}' AS DECIMAL(30, 0)) / "
            f"CAST('{10**28}' AS DECIMAL(29, 0)) AS DECIMAL(10, 2))",
            read="duckdb",
        )
        translated = exact_decimal_quotients(tree, decimal_scaled_integers=True).sql(
            "datafusion", unsupported_level=sqlglot.ErrorLevel.RAISE
        )
        with engines.connect("datafusion") as fusion:
            self.assertEqual(fusion.execute(translated), [(10,)])

    def test_ignore_nulls_window(self):
        self.assertSameRows(
            "SELECT i, last_value(x IGNORE NULLS) OVER (PARTITION BY g ORDER BY i), "
            "first_value(x IGNORE NULLS) OVER (PARTITION BY g ORDER BY i DESC) FROM t",
            [
                (1, 10, 30),
                (2, 10, 30),
                (3, 30, 30),
                (4, None, 60),
                (5, None, 60),
                (6, 60, 60),
            ],
        )

    def test_star_exclude(self):
        self.assertSameRows("SELECT * EXCLUDE (g, x, s, k) FROM t WHERE i < 3", [(1,), (2,)])

    def test_try_cast_returns_null(self):
        self.assertSameRows(
            "SELECT i, TRY_CAST(s AS INTEGER), TRY_CAST(CAST(x AS VARCHAR) AS INTEGER) FROM t "
            "WHERE i IN (1, 4)",
            [(1, None, 10), (4, None, None)],
        )

    def test_strptime_and_strftime_formats(self):
        self.assertSameRows(
            "SELECT CAST(strptime(substring(l, 1, 8), '%Y%m%d') AS DATE), "
            "CAST(strptime(substring(l, 1, 15), '%Y%m%d-%H%M%S') AS TIMESTAMP), "
            "strftime(DATE '2020-03-04', '%Y%m%d') "
            "FROM (SELECT '20200102-030405|x' AS l) AS q",
            [
                (
                    datetime.date(2020, 1, 2),
                    datetime.datetime(2020, 1, 2, 3, 4, 5),
                    "20200304",
                )
            ],
        )

    def test_regexp_extract(self):
        self.assertSameRows(
            "SELECT i, regexp_extract(s, '([a-z])([0-9])', 2), regexp_extract(s, '[0-9]'), "
            "regexp_extract(s, '(q)', 1) FROM t",
            [
                (1, "1", "1", ""),
                (2, "2", "2", ""),
                (3, "3", "3", ""),
                (4, "1", "1", ""),
                (5, "2", "2", ""),
                (6, None, None, None),
            ],
        )

    def test_batch_number_from_a_windows_or_posix_path(self):
        self.assertSameRows(
            "SELECT CAST(regexp_extract(p, '[/\\\\]Batch([0-9]+)[/\\\\][^/\\\\]+$', 1) AS INTEGER) "
            "FROM (VALUES ('C:\\data\\Batch2\\Trade.txt'), ('/x/Batch13/Trade.txt'), "
            "(CAST(NULL AS VARCHAR))) AS v(p)",
            [(2,), (13,), (None,)],
        )

    def test_arg_max_and_arg_min_aggregate(self):
        self.assertSameRows(
            "SELECT g, arg_max(s, k), arg_min(s, k), arg_max(i, x), "
            "arg_max(s, k) FILTER (WHERE i > 1) FROM t GROUP BY g",
            [("a", "x2", "x1", 3, "x2"), ("b", "y2", "y1", 6, "y2")],
        )

    def test_arg_max_over_a_range_frame(self):
        self.assertSameRows(
            "SELECT i, arg_max(s, k) OVER (ORDER BY i RANGE BETWEEN 2 PRECEDING AND CURRENT ROW) FROM t"
        )

    def test_temporary_table_is_a_plain_table(self):
        expected, actual = self.both(
            "CREATE TEMPORARY TABLE tmp AS SELECT i FROM t WHERE i < 3; SELECT i FROM tmp"
        )
        self.assertEqual(actual, expected)
        self.assertEqual(expected, [(1,), (2,)])

    def test_named_placeholders_bind_by_name(self):
        import datafusion

        sql = sqlglot.parse_one("SELECT $batch_id AS b, $name AS n", read="duckdb").sql(
            "datafusion"
        )
        self.assertEqual(sql, "SELECT $batch_id AS b, $name AS n")
        rows = (
            datafusion.SessionContext()
            .sql(sql, param_values={"batch_id": 3, "name": "x"})
            .to_pylist()
        )
        self.assertEqual(rows, [{"b": 3, "n": "x"}])


@requires_engine("datafusion")
@requires_engine("duckdb")
class TestUpdateToRebuild(unittest.TestCase):
    """The rebuilt table equals the table DuckDB's own ``UPDATE`` leaves."""

    def check(self, setup, update, table, columns, order, extra=()):
        columns_map = {table: columns}
        update = update.replace("$batch_id", "7")
        select = f"SELECT * FROM {table} ORDER BY {order}"
        rebuilt = update_to_rebuild(sqlglot.parse_one(update, read="duckdb"), columns_map)
        self.assertIsInstance(rebuilt, exp.Create)
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            for statement in setup:
                duck.execute(statement)
                fusion.execute(statement)
            duck.execute(update)
            expected = normalized(duck.execute(select))
            fusion.execute(rebuilt.sql("datafusion"))
            actual = normalized(fusion.execute(select))
            for statement in extra:
                fusion.execute(statement)
        self.assertEqual(actual, expected)
        return expected

    def test_in_subquery_and_scalar_subquery_value(self):
        expected = self.check(
            setup=(
                "CREATE TABLE DimCustomer AS SELECT * FROM (VALUES "
                "(1, 'a', true, DATE '9999-12-31'), (1, 'a0', false, DATE '2020-01-01'), "
                "(2, 'b', true, DATE '9999-12-31'), (3, 'c', true, DATE '9999-12-31'), "
                "(NULL, 'n', true, DATE '9999-12-31')) AS v(CustomerID, Name, IsCurrent, EndDate)",
                "CREATE TABLE customer_changes AS SELECT * FROM (VALUES (1), (1), (3), (NULL)) AS v(customerid)",
                "CREATE TABLE BatchDate AS SELECT * FROM (VALUES (7, DATE '2021-03-04')) AS v(batchid, batchdate)",
            ),
            update=(
                "UPDATE DimCustomer SET IsCurrent = false, "
                "EndDate = (SELECT batchdate FROM BatchDate WHERE batchid = $batch_id) "
                "WHERE IsCurrent AND CustomerID IN (SELECT customerid FROM customer_changes)"
            ),
            table="DimCustomer",
            columns={
                "CustomerID": "BIGINT",
                "Name": "VARCHAR",
                "IsCurrent": "BOOLEAN",
                "EndDate": "DATE",
            },
            order="Name",
        )
        self.assertEqual(
            expected,
            [
                (1, "a", False, datetime.date(2021, 3, 4)),
                (1, "a0", False, datetime.date(2020, 1, 1)),
                (2, "b", True, datetime.date(9999, 12, 31)),
                (3, "c", False, datetime.date(2021, 3, 4)),
                (None, "n", True, datetime.date(9999, 12, 31)),
            ],
        )

    def test_from_with_inner_and_left_joins_and_aliased_target(self):
        expected = self.check(
            setup=(
                "CREATE TABLE DimTrade AS SELECT * FROM (VALUES "
                "(1, 'ACTV', 5, 10, NULL), (2, 'ACTV', 6, 11, 20), (3, 'ACTV', 7, 12, 30)) "
                "AS v(TradeID, Status, Quantity, SK_CloseDateID, BatchID)",
                "CREATE TABLE trade_changes AS SELECT * FROM (VALUES "
                "(1, 'CMPT', 8, TIMESTAMP '2020-01-02 00:00:00'), "
                "(2, 'CMPT', 9, NULL), (4, 'CMPT', 1, NULL)) AS v(t_id, t_st_id, quantity, close_ts)",
                "CREATE TABLE StatusType AS SELECT * FROM (VALUES ('CMPT', 'Completed')) AS v(ST_ID, ST_NAME)",
                "CREATE TABLE DimDate AS SELECT * FROM (VALUES (DATE '2020-01-02', 99)) AS v(DateValue, SK_DateID)",
            ),
            update=(
                "UPDATE DimTrade AS t SET Status = st.ST_NAME, Quantity = c.quantity, "
                "SK_CloseDateID = coalesce(xd.SK_DateID, t.SK_CloseDateID), BatchID = $batch_id "
                "FROM trade_changes AS c JOIN StatusType AS st ON st.ST_ID = c.t_st_id "
                "LEFT JOIN DimDate AS xd ON xd.DateValue = CAST(c.close_ts AS DATE) "
                "WHERE t.TradeID = c.t_id"
            ),
            table="DimTrade",
            columns={
                "TradeID": "BIGINT",
                "Status": "VARCHAR",
                "Quantity": "INTEGER",
                "SK_CloseDateID": "BIGINT",
                "BatchID": "INTEGER",
            },
            order="TradeID",
        )
        self.assertEqual(
            expected,
            [(1, "Completed", 8, 99, 7), (2, "Completed", 9, 11, 7), (3, "ACTV", 7, 12, 30)],
        )

    def test_unaliased_target_qualified_in_where_and_not_equal_predicate(self):
        setup = (
            "CREATE TABLE Prospect AS SELECT * FROM (VALUES "
            "(1, 'a', false, 1), (2, 'b', true, 1), (3, 'c', false, 1)) "
            "AS v(AgencyID, LastName, IsCustomer, BatchID)",
            "CREATE TABLE flags AS SELECT * FROM (VALUES (1, true), (2, true), (9, true)) "
            "AS v(agencyid, is_customer)",
        )
        expected = self.check(
            setup=setup,
            update=(
                "UPDATE Prospect SET IsCustomer = f.is_customer FROM flags AS f "
                "WHERE Prospect.AgencyID = f.agencyid AND Prospect.IsCustomer <> f.is_customer"
            ),
            table="Prospect",
            columns=["AgencyID", "LastName", "IsCustomer", "BatchID"],
            order="AgencyID",
        )
        self.assertEqual(expected, [(1, "a", True, 1), (2, "b", True, 1), (3, "c", False, 1)])

    def test_source_predicates_and_null_target_values(self):
        expected = self.check(
            setup=(
                "CREATE TABLE FactWatches AS SELECT * FROM (VALUES "
                "(1, 10, NULL, 0), (1, 11, NULL, 0), (2, 10, 5, 0), (3, 10, NULL, 0)) "
                "AS v(SK_CustomerID, SK_SecurityID, SK_DateID_DateRemoved, BatchID)",
                "CREATE TABLE watch_changes AS SELECT * FROM (VALUES "
                "('S1', 100, NULL, DATE '2020-05-05'), ('S2', 100, DATE '2020-01-01', DATE '2020-05-05'), "
                "('S1', 300, NULL, DATE '2020-05-05')) AS v(symbol, customerid, dateplaced, dateremoved)",
                "CREATE TABLE DimDate AS SELECT * FROM (VALUES (DATE '2020-05-05', 77)) AS v(DateValue, SK_DateID)",
                "CREATE TABLE DimCustomer AS SELECT * FROM (VALUES (100, 1), (300, 3)) AS v(CustomerID, SK_CustomerID)",
                "CREATE TABLE DimSecurity AS SELECT * FROM (VALUES ('S1', 10), ('S2', 11)) AS v(Symbol, SK_SecurityID)",
            ),
            update=(
                "UPDATE FactWatches AS f SET SK_DateID_DateRemoved = removed.SK_DateID, BatchID = $batch_id "
                "FROM watch_changes AS w JOIN DimDate AS removed ON removed.DateValue = w.dateremoved "
                "JOIN DimCustomer AS c ON c.CustomerID = w.customerid "
                "JOIN DimSecurity AS s ON s.Symbol = w.symbol "
                "WHERE w.dateplaced IS NULL AND f.SK_CustomerID = c.SK_CustomerID "
                "AND f.SK_SecurityID = s.SK_SecurityID AND f.SK_DateID_DateRemoved IS NULL"
            ),
            table="FactWatches",
            columns=["SK_CustomerID", "SK_SecurityID", "SK_DateID_DateRemoved", "BatchID"],
            order="SK_CustomerID, SK_SecurityID",
        )
        self.assertEqual(
            expected, [(1, 10, 77, 7), (1, 11, None, 0), (2, 10, 5, 0), (3, 10, 77, 7)]
        )

    def test_update_without_where_sets_every_row(self):
        expected = self.check(
            setup=("CREATE TABLE T AS SELECT * FROM (VALUES (1, 'a'), (2, 'b')) AS v(k, v)",),
            update="UPDATE T SET v = 'z'",
            table="T",
            columns=["k", "v"],
            order="k",
        )
        self.assertEqual(expected, [(1, "z"), (2, "z")])

    def test_retargeted_rebuild_runs_against_the_copy(self):
        update = (
            "UPDATE Prospect SET IsCustomer = f.is_customer FROM flags AS f "
            "WHERE Prospect.AgencyID = f.agencyid"
        )
        rebuilt = retarget_tables(
            update_to_rebuild(
                sqlglot.parse_one(update, read="duckdb"), {"Prospect": ["AgencyID", "IsCustomer"]}
            ),
            {"Prospect": "Prospect__new"},
        )
        with engines.connect("datafusion") as fusion:
            fusion.execute(
                "CREATE TABLE Prospect__new AS SELECT * FROM (VALUES (1, false), (2, false)) AS v(AgencyID, IsCustomer)"
            )
            fusion.execute("CREATE TABLE Prospect AS SELECT * FROM Prospect__new")
            fusion.execute(
                "CREATE TABLE flags AS SELECT * FROM (VALUES (2, true)) AS v(agencyid, is_customer)"
            )
            fusion.execute(rebuilt.sql("datafusion"))
            self.assertEqual(
                sorted(fusion.execute("SELECT * FROM Prospect__new")), [(1, False), (2, True)]
            )
            self.assertEqual(
                sorted(fusion.execute("SELECT * FROM Prospect")), [(1, False), (2, False)]
            )


@requires_engine("datafusion")
@requires_engine("duckdb")
class TestAggregateCorrelatedScalarSubqueries(unittest.TestCase):
    SETUP = (
        "CREATE TABLE Audit AS SELECT * FROM (VALUES "
        "('A', 1, 'n', 10), ('A', 2, 'n', 20), ('B', 1, 'n', 30)) AS v(DataSet, BatchID, Attribute, Value)",
        "CREATE TABLE Msg AS SELECT * FROM (VALUES (1, 'x'), (2, 'y'), (3, 'z')) AS v(BatchID, Text)",
    )
    QUERY = (
        "SELECT a.BatchID, "
        "(SELECT Value FROM Audit WHERE DataSet = 'A' AND Attribute = 'n' AND BatchID = a.BatchID), "
        "(SELECT Value + 1 FROM Audit WHERE DataSet = 'B' AND BatchID = a.BatchID) "
        "FROM Msg a WHERE (SELECT Value FROM Audit WHERE DataSet = 'A' AND BatchID = a.BatchID) < 15 "
        "OR a.BatchID = 3 ORDER BY 1"
    )

    def test_original_is_refused_and_rewrite_equals_duckdb(self):
        tree = sqlglot.parse_one(self.QUERY, read="postgres")
        rewritten = aggregate_correlated_scalar_subqueries(tree)
        self.assertEqual(rewritten.sql("postgres").count("MAX("), 3)
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            for statement in self.SETUP:
                duck.execute(statement)
                fusion.execute(statement)
            expected = duck.execute(self.QUERY)
            with self.assertRaises(Exception) as raised:
                fusion.execute(tree.sql("datafusion"))
            self.assertIn("aggregated", str(raised.exception))
            self.assertEqual(duck.execute(rewritten.sql("duckdb")), expected)
            self.assertEqual(fusion.execute(rewritten.sql("datafusion")), expected)
        self.assertEqual(expected, [(1, 10, 31), (3, None, None)])


@requires_engine("chdb")
@requires_engine("datafusion")
@requires_engine("duckdb")
class TestScalarSubqueryRewriteFailsOnSeveralRows(unittest.TestCase):
    """A scalar subquery over several rows is an error; the rewrite must not pick a row."""

    QUERY = "SELECT o.k, (SELECT v FROM t WHERE t.k = o.k) FROM o ORDER BY 1"
    ROWS = {
        "unique": ((1, 10), (2, 5), (4, None)),
        "duplicate": ((1, 10), (2, 5), (2, 6)),
        "duplicate nulls": ((1, 10), (4, None), (4, None)),
    }

    def run_all(self, rows):
        from chdb import session

        rewritten = aggregate_correlated_scalar_subqueries(
            sqlglot.parse_one(self.QUERY, read="duckdb")
        )
        outcomes = {}
        values = ", ".join(f"({k}, {'NULL' if v is None else v})" for k, v in rows)
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            setup = (
                "CREATE TABLE o AS SELECT * FROM (VALUES (1), (2), (3), (4)) AS v(k)",
                f"CREATE TABLE t AS SELECT * FROM (VALUES {values}) AS v(k, v)",
            )
            for statement in setup:
                duck.execute(statement)
                fusion.execute(statement)
            engines_ = {
                "duckdb": lambda: duck.execute(rewritten.sql("duckdb")),
                "datafusion": lambda: fusion.execute(rewritten.sql("datafusion")),
            }
            chdb_session = session.Session()
            for table in ("o", "t"):
                chdb_session.query(f"DROP TABLE IF EXISTS {table}")
            chdb_session.query(
                "CREATE TABLE o ENGINE = Memory AS SELECT * FROM values('k Int64', (1), (2), (3), (4))"
            )
            chdb_session.query(
                "CREATE TABLE t ENGINE = Memory AS SELECT * FROM "
                f"values('k Int64, v Nullable(Int64)', {values})"
            )
            engines_["chdb"] = lambda: [
                tuple(line.split("\t"))
                for line in str(
                    chdb_session.query(rewritten.sql("clickhouse"), "TabSeparated")
                ).splitlines()
            ]
            for name, run in engines_.items():
                try:
                    outcomes[name] = [
                        tuple(None if x in (None, "\\N") else str(x) for x in r) for r in run()
                    ]
                except Exception as error:
                    outcomes[name] = error
        return outcomes

    def test_unique_rows_and_missing_rows_are_unchanged(self):
        outcomes = self.run_all(self.ROWS["unique"])
        expected = [("1", "10"), ("2", "5"), ("3", None), ("4", None)]
        self.assertEqual(outcomes, {"duckdb": expected, "datafusion": expected, "chdb": expected})

    def test_several_rows_raise_on_every_engine(self):
        for label in ("duplicate", "duplicate nulls"):
            outcomes = self.run_all(self.ROWS[label])
            for name, outcome in outcomes.items():
                with self.subTest(label=label, engine=name):
                    self.assertIsInstance(outcome, Exception)
                    self.assertIn("scalar subquery returned 2 rows", str(outcome))


@requires_engine("datafusion")
class TestFlagInequalityOnDataFusion(unittest.TestCase):
    def test_rewritten_comparisons_run_on_boolean_flags(self):
        sql = "SELECT k FROM f WHERE IsCurrent <> 1 AND IsCurrent != 1 OR IsCurrent = 1 AND k = 3 ORDER BY k"
        rewritten = flag_comparisons_to_boolean(
            sqlglot.parse_one(sql, read="postgres"), ["IsCurrent"]
        )
        with engines.connect("datafusion") as fusion:
            fusion.execute(
                "CREATE TABLE f AS SELECT * FROM (VALUES (1, false), (2, NULL), (3, true), (4, true)) AS v(k, IsCurrent)"
            )
            with self.assertRaises(Exception):
                fusion.execute(sqlglot.parse_one(sql, read="postgres").sql("datafusion"))
            self.assertEqual(fusion.execute(rewritten.sql("datafusion")), [(1,), (3,)])


@requires_engine("duckdb")
class TestStagingRewritesOnDuckDB(unittest.TestCase):
    def test_table_function_and_cte_replacement_read_the_staged_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rows.csv"
            path.write_text("1|a\n2|b\n")
            source = (
                "CREATE OR REPLACE TABLE out AS SELECT * EXCLUDE (filename), 1 AS flag "
                f"FROM read_csv('{path.as_posix()}', delim = '|', header = false, filename = true, "
                "columns = {'k': 'BIGINT', 'v': 'VARCHAR'})"
            )
            replaced = replace_table_function(
                sqlglot.parse_one(source, read="duckdb"), "read_csv", "staged", expected=1
            ).sql("duckdb")
            with engines.connect("duckdb") as duck:
                duck.execute(source)
                expected = duck.execute("SELECT k, v, flag FROM out ORDER BY k")
                duck.execute("CREATE TABLE staged AS SELECT k, v, 'f' AS filename FROM out")
                duck.execute("DROP TABLE out")
                duck.execute(replaced)
                self.assertEqual(duck.execute("SELECT k, v, flag FROM out ORDER BY k"), expected)

    def test_replaced_cte_feeds_the_main_query(self):
        source = (
            "CREATE OR REPLACE TABLE out AS WITH actions AS (SELECT unnest([1, 2]) AS node), "
            "fields AS (SELECT node * 10 AS a FROM actions) SELECT a + 1 AS r FROM fields"
        )
        replaced = replace_cte(sqlglot.parse_one(source, read="duckdb"), "fields", "staged")
        self.assertEqual(
            replaced.sql("duckdb"),
            "CREATE OR REPLACE TABLE out AS WITH fields AS (SELECT * FROM staged) "
            "SELECT a + 1 AS r FROM fields",
        )
        with engines.connect("duckdb") as duck:
            duck.execute("CREATE TABLE staged AS SELECT * FROM (VALUES (10), (20)) AS v(a)")
            duck.execute(replaced.sql("duckdb"))
            self.assertEqual(duck.execute("SELECT r FROM out ORDER BY r"), [(11,), (21,)])


@requires_engine("datafusion")
@requires_engine("duckdb")
class TestDecorrelateAggregateScalarSubqueries(unittest.TestCase):
    """DuckDB runs the original; the rewrite must give its rows on DuckDB and on DataFusion."""

    SETUP = (
        "CREATE TABLE o AS SELECT * FROM (VALUES (1, 1), (1, 1), (2, 1), (NULL, 1), (3, 2), (9, 2)) "
        "AS v(k, g)",
        "CREATE TABLE t AS SELECT * FROM (VALUES (1, 10, 1), (1, 20, 0), (2, 5, 1), (3, 7, 1), "
        "(NULL, 99, 1)) AS v(k, v, f)",
        "CREATE TABLE d AS SELECT * FROM (VALUES (1, 100), (2, 50)) AS v(k, n)",
        "CREATE TABLE c AS SELECT * FROM (VALUES (1, 60), (1, 150), (2, 10), (2, 60), (3, 1)) AS v(k, e)",
    )

    def check(self, query):
        tree = sqlglot.parse_one(query, read="postgres")
        rewritten = decorrelate_aggregate_scalar_subqueries(
            aggregate_correlated_scalar_subqueries(tree)
        )
        self.assertNotIn("SELECT COUNT(*) FROM t", rewritten.sql("postgres"))
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            for statement in self.SETUP:
                duck.execute(statement)
                fusion.execute(statement)
            expected = sorted(duck.execute(tree.sql("duckdb")), key=sort_key)
            self.assertEqual(sorted(duck.execute(rewritten.sql("duckdb")), key=sort_key), expected)
            self.assertEqual(
                sorted(fusion.execute(rewritten.sql("datafusion")), key=sort_key), expected
            )
        return expected

    def test_inequality_correlation_counts_zero_and_sums_null(self):
        rows = self.check(
            "SELECT o.k, (SELECT COUNT(*) FROM t WHERE t.k <= o.k AND t.f = 1), "
            "(SELECT SUM(v) FROM t WHERE t.k = o.k) FROM o"
        )
        self.assertIn((None, 0, None), rows)
        self.assertIn((9, 3, None), rows)
        self.assertEqual(rows.count((1, 1, 30)), 2)

    def test_correlated_subquery_in_a_join_condition(self):
        rows = self.check(
            "SELECT o.k, c.e FROM o JOIN c ON c.k = o.k AND c.e <= "
            "(SELECT MAX(d.n) FROM d WHERE d.k = o.k)"
        )
        self.assertEqual(
            sorted(rows, key=sort_key), sorted([(1, 60), (1, 60), (2, 10)], key=sort_key)
        )

    def test_nested_correlated_subqueries_and_an_uncorrelated_one(self):
        rows = self.check(
            "SELECT DISTINCT o.g, CASE WHEN (SELECT COUNT(*) FROM t WHERE t.k = o.g AND "
            "(t.v < (SELECT MAX(d.n) FROM d WHERE d.k = o.g) OR "
            "t.v > (SELECT n FROM d WHERE k = 2))) = 0 THEN 'none' ELSE 'some' END FROM o"
        )
        self.assertEqual(sorted(rows), [(1, "some"), (2, "some")])

    def test_several_rows_still_raise_after_decorrelation(self):
        query = "SELECT o.k, (SELECT v FROM dup WHERE dup.k = o.k) FROM o"
        tree = decorrelate_aggregate_scalar_subqueries(
            aggregate_correlated_scalar_subqueries(sqlglot.parse_one(query, read="postgres"))
        )
        self.assertNotIn("SELECT v FROM dup", tree.sql("postgres"))
        setup = (
            "CREATE TABLE o AS SELECT * FROM (VALUES (1), (2)) AS v(k)",
            "CREATE TABLE dup AS SELECT * FROM (VALUES (1, 10), (2, 5), (2, 6)) AS v(k, v)",
        )
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            for statement in setup:
                duck.execute(statement)
                fusion.execute(statement)
            for engine, dialect in ((duck, "duckdb"), (fusion, "datafusion")):
                with self.subTest(engine=dialect), self.assertRaises(Exception) as raised:
                    engine.execute(tree.sql(dialect))
                self.assertIn("scalar subquery returned 2 rows", str(raised.exception))

    def test_unsupported_shapes_are_left_alone(self):
        query = (
            "SELECT (SELECT SUM(v) FROM t WHERE t.k = o.k GROUP BY t.k), "
            "(SELECT SUM(v) FROM t WHERE t.k = o.k LIMIT 1), (SELECT v FROM t WHERE t.k = o.k) FROM o"
        )
        tree = sqlglot.parse_one(query, read="postgres")
        self.assertEqual(decorrelate_aggregate_scalar_subqueries(tree).sql(), tree.sql())


@requires_engine("chdb")
@requires_engine("duckdb")
class TestClickHouseTpcdiRewritesOnChdb(unittest.TestCase):
    def test_interval_frame_self_join_equals_the_window(self):
        import datetime
        import random

        from chdb import session

        random.seed(7)
        rows = []
        for symbol in ("A", "B", None):
            day = datetime.date(1999, 1, 1)
            while day < datetime.date(2003, 1, 1):
                if random.random() < 0.8:
                    for _ in range(random.choice([1, 1, 2])):
                        rows.append(
                            (symbol, day, random.randint(100, 9000), random.randint(100, 9000))
                        )
                day += datetime.timedelta(days=1)
        rows += [
            ("A", datetime.date(2000, 2, 29), 5000, 5000),
            ("A", datetime.date(2001, 3, 1), 5100, 4900),
        ]
        query = (
            "SELECT s, d, h, max(h) OVER w AS hi, min(l) OVER w AS lo, count(*) OVER w AS c, "
            "arg_max(d, h * 100000 - date_diff('day', DATE '1800-01-01', d)) OVER w AS hd, "
            "arg_min(d, l * 100000 + date_diff('day', DATE '1800-01-01', d)) OVER w AS ld FROM t "
            "WINDOW w AS (PARTITION BY s ORDER BY d RANGE BETWEEN INTERVAL '1 year -1 day' "
            "PRECEDING AND CURRENT ROW)"
        )
        tree = sqlglot.parse_one(query, read="duckdb")
        rewritten = range_windows_to_self_join(tree)
        with engines.connect("duckdb") as duck:
            duck.execute("CREATE TABLE t (s VARCHAR, d DATE, h BIGINT, l BIGINT)")
            for symbol, day, high, low in rows:
                literal = "NULL" if symbol is None else f"'{symbol}'"
                duck.execute(f"INSERT INTO t VALUES ({literal}, DATE '{day}', {high}, {low})")

            def canonical(result):
                return sorted(tuple("None" if v is None else str(v) for v in row) for row in result)

            expected = canonical(duck.execute(query))
            self.assertEqual(canonical(duck.execute(rewritten.sql("duckdb"))), expected)
        chdb_session = session.Session()
        chdb_session.query(
            "CREATE TABLE t (s Nullable(String), d Date32, h Int64, l Int64) ENGINE = Memory"
        )
        values = ", ".join(
            f"({'NULL' if s is None else repr(s)}, '{d}', {h}, {l})" for s, d, h, l in rows
        )
        chdb_session.query(f"INSERT INTO t VALUES {values}")
        out = str(
            chdb_session.query(wide_date_types(rewritten).sql("clickhouse"), "TabSeparated")
        ).rstrip("\n")
        actual = sorted(
            tuple("None" if v == "\\N" else v for v in line.split("\t")) for line in out.split("\n")
        )
        self.assertEqual(actual, expected)

    def test_try_cast_to_decimal_is_null_beyond_the_declared_integer_digits(self):
        values = (
            "3.15576E10",
            "31557600000",
            "9999999999.99999",
            "-31557600000",
            "1.5E3",
            "abc",
            "",
        )
        for value in values:
            sql = f"SELECT TRY_CAST('{value}' AS DECIMAL(15, 5))"
            with self.subTest(value):
                (duck,) = engines.execute("duckdb", sql)[0]
                (chdb,) = engines.execute(
                    "chdb", sqlglot.transpile(sql, "duckdb", "clickhouse")[0]
                )[0]
                self.assertEqual(
                    None if chdb == "\\N" else float(chdb), None if duck is None else float(duck)
                )

    def test_dates_and_placeholders_keep_their_values(self):
        tree = sqlglot.parse_one(
            "SELECT CAST(strptime($s, '%Y%m%d-%H%M%S') AS TIMESTAMP), DATE '1800-01-01', "
            "DATE '9999-12-31', CAST(strptime($d, '%Y%m%d') AS DATE), $n + 1",
            read="duckdb",
        )
        sql = type_placeholders(wide_date_types(tree), {"s": "VARCHAR", "d": "VARCHAR", "n": "INT"})
        text = sql.sql("clickhouse")
        self.assertIn("{n: Int32}", text)
        bound = (
            text.replace("{s: String}", "'20200102-030405'")
            .replace("{d: String}", "'20200229'")
            .replace("{n: Int32}", "41")
        )
        (row,) = engines.execute("chdb", bound)
        self.assertEqual(
            row,
            ("2020-01-02 03:04:05.000000", "1800-01-01", "9999-12-31", "2020-02-29", "42"),
        )

    def test_wide_dates_match_duckdb_for_shipped_formats_and_casts(self):
        for day in ("1967-01-02", "1800-01-01", "9999-12-31"):
            with self.subTest(day=day):
                compact = day.replace("-", "")
                source = (
                    "SELECT strptime(d, '%Y%m%d'), strptime(ts, '%Y%m%d-%H%M%S'), "
                    "CAST(strptime(d, '%Y%m%d') AS DATE), "
                    "CAST(strptime(ts, '%Y%m%d-%H%M%S') AS TIMESTAMP), "
                    "CAST(iso_date AS DATE), CAST(iso_timestamp AS TIMESTAMP) "
                    f"FROM (SELECT '{compact}' AS d, '{compact}-123456' AS ts, "
                    f"'{day}' AS iso_date, '{day} 12:34:56.123456' AS iso_timestamp) AS dates"
                )
                sql = wide_date_types(sqlglot.parse_one(source, read="duckdb")).sql("clickhouse")
                (reference,) = engines.execute("duckdb", source)
                expected = (
                    f"{day} 00:00:00.000000",
                    f"{day} 12:34:56.000000",
                    day,
                    f"{day} 12:34:56.000000",
                    day,
                    f"{day} 12:34:56.123456",
                )
                self.assertEqual(
                    tuple(
                        v.isoformat(" ", timespec="microseconds")
                        if hasattr(v, "hour")
                        else v.isoformat()
                        for v in reference
                    ),
                    expected,
                )
                self.assertEqual(engines.execute("chdb", sql), [expected])

    def test_lowercase_identifiers_find_tables_created_in_lowercase(self):
        tree = sqlglot.parse_one(
            "SELECT A.BatchID FROM Audit AS A WHERE A.Value > 1", read="duckdb"
        )
        sql = lowercase_identifiers(tree, [".*"]).sql("clickhouse")
        from chdb import session

        chdb_session = session.Session()
        chdb_session.query("CREATE TABLE audit (batchid Int64, value Int64) ENGINE = Memory")
        chdb_session.query("INSERT INTO audit VALUES (1, 5), (2, 0)")
        self.assertEqual(str(chdb_session.query(sql, "TabSeparated")).strip(), "1")

    def test_min_and_max_of_text_are_cast_after_the_aggregate(self):
        # DuckDB takes MAX of the text first ('9' > '10'), then casts it for the comparison.
        from chdb import session

        queries = (
            "SELECT COUNT(*) FROM o WHERE (SELECT MAX(x) FROM u) = (SELECT SUM(n) FROM ten)",
            "SELECT COUNT(*) FROM o WHERE (SELECT MIN(x) FROM u) = (SELECT SUM(n) FROM ten)",
            "SELECT COUNT(*) FROM o WHERE (SELECT MAX(x) FROM u) = (SELECT SUM(n) FROM nine)",
            "SELECT COUNT(*) FROM o WHERE (SELECT MAX(x) FROM u) <> (SELECT SUM(n) FROM nine)",
        )
        chdb_session = session.Session()
        for name, rows in (("o", "(1)"), ("ten", "(10)"), ("nine", "(9)")):
            column = "k" if name == "o" else "n"
            chdb_session.query(f"CREATE TABLE {name} ({column} Int64) ENGINE = Memory")
            chdb_session.query(f"INSERT INTO {name} VALUES {rows}")
        chdb_session.query("CREATE TABLE u (x String) ENGINE = Memory")
        chdb_session.query("INSERT INTO u VALUES ('9'), ('10')")
        with engines.connect("duckdb") as duck:
            duck.execute("CREATE TABLE o AS SELECT 1 AS k")
            duck.execute("CREATE TABLE ten AS SELECT 10 AS n")
            duck.execute("CREATE TABLE nine AS SELECT 9 AS n")
            duck.execute("CREATE TABLE u AS SELECT * FROM (VALUES ('9'), ('10')) AS v(x)")
            for query in queries:
                with self.subTest(query=query):
                    tree = sqlglot.parse_one(query, read="duckdb")
                    rewritten = cast_compared_columns(tree, {"x": "BIGINT"})
                    expected = [tuple(map(str, row)) for row in duck.execute(query)]
                    self.assertEqual(
                        [tuple(map(str, row)) for row in duck.execute(rewritten.sql("duckdb"))],
                        expected,
                    )
                    got = str(chdb_session.query(rewritten.sql("clickhouse"), "TabSeparated"))
                    self.assertEqual(
                        [tuple(line.split("\t")) for line in got.splitlines()], expected
                    )


@requires_engine("duckdb")
class TestPostgresTpcdiRewritesOnDuckDB(unittest.TestCase):
    """The PostgreSQL text of each rewrite, run on DuckDB, must give the original's rows.

    PostgreSQL itself runs these only where a server exists; ``regexp_match`` and ``pg_input_is_valid`` have
    no DuckDB counterpart and are covered by their rendering tests.
    """

    SETUP = (
        "CREATE TABLE t AS SELECT * FROM (VALUES (1, 'a', 10, 'p', 3), (1, 'a', NULL, 'q', NULL), "
        "(1, 'a', 30, NULL, 1), (1, 'b', NULL, NULL, 2), (2, 'a', NULL, NULL, 5), (2, 'b', 7, 'z', 5), "
        "(3, 'c', NULL, NULL, NULL)) AS v(g, h, x, s, k)",
    )

    def same_rows(self, query, rewrite):
        rewritten = rewrite(sqlglot.parse_one(query, read="duckdb")).sql("postgres")
        with engines.connect("duckdb") as duck:
            for statement in self.SETUP:
                duck.execute(statement)
            expected = sorted(map(str, duck.execute(query)))
            self.assertEqual(sorted(map(str, duck.execute(rewritten))), expected)
        return expected

    def test_ignore_nulls_windows(self):
        rows = self.same_rows(
            "SELECT g, i, last_value(x IGNORE NULLS) OVER w, first_value(x IGNORE NULLS) OVER w, "
            "last_value(s IGNORE NULLS) OVER (PARTITION BY g ORDER BY i) "
            "FROM (SELECT *, row_number() OVER () AS i FROM t) "
            "WINDOW w AS (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
            ignore_nulls_to_array_agg,
        )
        self.assertEqual(len(rows), 7)

    def test_ignore_nulls_running_group_maximum_matches_ignore_nulls(self):
        rows = self.same_rows(
            "SELECT g, i, last_value(x IGNORE NULLS) OVER w AS lx, last_value(s IGNORE NULLS) OVER w AS ls, "
            "lead(i) OVER (PARTITION BY g ORDER BY i) AS nxt "
            "FROM (SELECT *, row_number() OVER () AS i FROM t) AS r WHERE h <> 'zz' "
            "WINDOW w AS (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
            ignore_nulls_to_running_group_max,
        )
        self.assertEqual(len(rows), 7)

    def test_strftime_and_strptime_parts_match_the_originals(self):
        with engines.connect("duckdb") as duck:
            duck.execute(
                "CREATE TABLE d AS SELECT * FROM (VALUES (DATE '2004-03-09', TIMESTAMP '1999-12-31 23:05:07.9', "
                "'20140421', '20140421-084101'), (DATE '9999-12-31', TIMESTAMP '0099-01-02 00:00:00', "
                "'19000101', '19000101-000000')) AS v(dt, ts, a, b)"
            )
            for query, rewrite in (
                (
                    "SELECT strftime(dt, '%Y%m%d'), strftime(ts, '%Y-%m-%d %H:%M:%S') FROM d",
                    strftime_to_date_parts,
                ),
                (
                    "SELECT strptime(a, '%Y%m%d'), strptime(b, '%Y%m%d-%H%M%S') FROM d",
                    to_timestamp_text_to_cast,
                ),
            ):
                with self.subTest(query):
                    rewritten = rewrite(sqlglot.parse_one(query, read="duckdb")).sql("postgres")
                    self.assertNotIn("TO_", rewritten)
                    self.assertEqual(
                        sorted(map(str, duck.execute(rewritten))),
                        sorted(map(str, duck.execute(query))),
                    )

    def test_arg_extremes_with_null_keys_values_and_filter(self):
        rows = self.same_rows(
            "SELECT g, arg_max(h, k), arg_min(h, k), arg_max(x, k) FILTER (WHERE g < 3), arg_max(s, k) "
            "FROM t GROUP BY g",
            arg_extremes_to_array_agg,
        )
        self.assertEqual(len(rows), 3)

    def test_star_exclude(self):
        self.same_rows(
            "SELECT * EXCLUDE (s, k), t.* EXCLUDE (g, h, x) FROM t",
            lambda tree: expand_star_exclude(tree, {"t": ["g", "h", "x", "s", "k"]}),
        )


class DistinctRangeLookups:
    SETUP = (
        "CREATE OR REPLACE TABLE raw (id INT, k VARCHAR, st VARCHAR, ts TIMESTAMP)",
        "INSERT INTO raw VALUES (1, 'a', 'x', '2020-01-01 00:00'), (2, 'a', 'x', '2020-01-01 23:59'), "
        "(2, 'a', 'x', '2020-01-01 23:59'), (3, 'a', 'x', '2020-02-01 12:00'), (4, 'b', 'x', '2020-01-15 00:00'), "
        "(5, NULL, 'x', '2020-01-15 00:00'), (6, 'a', 'x', NULL), (7, 'none', 'x', '2020-01-15 00:00'), "
        "(8, 'a', 'missing', '2020-01-15 00:00'), (9, 'a', 'x', '2019-12-31 00:00')",
        "CREATE OR REPLACE TABLE status (id VARCHAR, name VARCHAR)",
        "INSERT INTO status VALUES ('x', 'Done')",
        "CREATE OR REPLACE TABLE security (sk INT, company INT, symbol VARCHAR, lo DATE, hi DATE)",
        "INSERT INTO security VALUES (1, 10, 'a', '2020-01-01', '2020-02-01'), "
        "(2, 20, 'a', '2020-02-01', '9999-12-31'), (3, 30, 'a', '2020-01-01', '2020-03-01'), "
        "(3, 30, 'a', '2020-01-01', '2020-03-01'), (4, 40, 'b', NULL, '9999-12-31'), "
        "(5, 50, 'b', '2020-01-01', NULL), (6, 60, NULL, '2000-01-01', '9999-12-31')",
    )
    QUERY = (
        "WITH history AS (SELECT id, min(ts) AS create_ts FROM raw GROUP BY id), "
        "trades AS (SELECT t.*, h.create_ts FROM raw AS t JOIN history AS h ON h.id = t.id) "
        "SELECT t.id, st.name, s.sk, s.company, s.symbol FROM trades AS t "
        "JOIN status AS st ON st.id = t.st "
        "JOIN security AS s ON s.symbol = t.k AND CAST(t.create_ts AS DATE) >= s.lo "
        "AND CAST(t.create_ts AS DATE) < s.hi"
    )

    COLUMNS = {
        "raw": {"id": "INT", "k": "VARCHAR", "st": "VARCHAR", "ts": "TIMESTAMP"},
        "security": {
            "sk": "INT",
            "company": "INT",
            "symbol": "VARCHAR",
            "lo": "DATE",
            "hi": "DATE",
        },
    }

    def render(self, tree):
        return tree.sql("duckdb")

    def rewrite(self, query):
        rewritten = self.render(
            prejoin_distinct_range_lookups(
                sqlglot.parse_one(query, read="duckdb"), {"security": "trades"}, self.COLUMNS
            )
        )
        self.assertIn("__bb_lookup", rewritten)
        return rewritten


@requires_engine("databend")
@requires_engine("duckdb")
class TestPrejoinDistinctRangeLookupsOnDatabend(DistinctRangeLookups, unittest.TestCase):
    def render(self, tree):
        return databend_functions(tree).sql("snowflake")

    def test_rows_match_the_original_join_and_duckdb(self):
        original = self.render(sqlglot.parse_one(self.QUERY, read="duckdb"))
        with engines.connect("databend") as databend, engines.connect("duckdb") as duck:
            for statement in self.SETUP:
                databend.execute(statement)
                duck.execute(statement)
            expected, before, after = (
                sorted(tuple(map(str, row)) for row in rows)
                for rows in (
                    duck.execute(self.QUERY),
                    databend.execute(original),
                    databend.execute(self.rewrite(self.QUERY)),
                )
            )
        self.assertEqual(before, expected)
        self.assertEqual(after, expected)
        self.assertEqual(len(expected), 12)


@requires_engine("duckdb")
class TestPrejoinDistinctRangeLookupsOnDuckDB(DistinctRangeLookups, unittest.TestCase):
    def test_rows_columns_and_types_match(self):
        with engines.connect("duckdb") as duck:
            for statement in self.SETUP:
                duck.execute(statement)
            for query in (self.QUERY, self.QUERY + " WHERE t.id < 3"):
                rewritten = self.rewrite(query)
                expected = sorted(duck.execute(query), key=sort_key)
                self.assertEqual(sorted(duck.execute(rewritten), key=sort_key), expected)
                self.assertEqual(
                    duck.execute(f"DESCRIBE {rewritten}"), duck.execute(f"DESCRIBE {query}")
                )
            expected = duck.execute(self.QUERY)
        self.assertEqual(sum(row[0] == 1 for row in expected), 3)
        self.assertEqual(sum(row[0] == 2 for row in expected), 6)
        self.assertEqual({row[0] for row in expected}, {1, 2, 3})

    def test_random_versions_with_nulls_overlaps_and_duplicates_match(self):
        rewritten, matched = self.rewrite(self.QUERY), 0
        for seed in range(40):
            rng = random.Random(seed)
            days = [None, *(f"2020-01-{day:02d}" for day in range(1, 13))]
            raw = [
                (
                    rng.randrange(40),
                    rng.choice(["a", "b", "none", None]),
                    rng.choice(["x", "x", "missing"]),
                    day and f"{day} {rng.choice(['00:00:00', '23:59:59'])}",
                )
                for day in rng.choices(days, k=80)
            ]
            security = [
                (
                    rng.randrange(6),
                    rng.randrange(3),
                    rng.choice(["a", "b", None]),
                    *rng.choices(days, k=2),
                )
                for _ in range(14)
            ]
            security += rng.sample(security, 4)
            with self.subTest(seed=seed), engines.connect("duckdb") as duck:
                for statement in self.SETUP:
                    duck.execute(statement)
                for table, rows in (("raw", raw), ("security", security)):
                    duck.execute(f"DELETE FROM {table}")
                    values = ", ".join(
                        "(" + ", ".join("NULL" if v is None else repr(v) for v in row) + ")"
                        for row in rows
                    )
                    duck.execute(f"INSERT INTO {table} VALUES {values}")
                expected = sorted(duck.execute(self.QUERY), key=sort_key)
                self.assertEqual(sorted(duck.execute(rewritten), key=sort_key), expected)
                matched += len(expected)
        self.assertGreater(matched, 500)

    def test_a_conversion_error_inside_the_source_is_still_raised(self):
        query = self.QUERY.replace(
            "trades AS (SELECT t.*,", "trades AS (SELECT CAST(t.k AS INT) AS n, t.*,"
        )
        with engines.connect("duckdb") as duck:
            for statement in self.SETUP:
                duck.execute(statement)
            for sql in (query, self.rewrite(query)):
                with self.assertRaisesRegex(Exception, "Conversion"):
                    duck.execute(sql.replace("SELECT t.id,", "SELECT t.n, t.id,"))


@requires_engine("chdb")
@requires_engine("datafusion")
@requires_engine("duckdb")
class TestDecorrelationOnThreeEngines(unittest.TestCase):
    def run_all(self, setup_rows, query, rewrite):
        """Return the rows (or the error) of the original on DuckDB and of the rewrite on each engine."""
        from chdb import session

        tree = sqlglot.parse_one(query, read="postgres")
        rewritten = rewrite(tree)
        statements = {
            name: f"CREATE TABLE {name} AS SELECT * FROM (VALUES {rows}) AS v({columns})"
            for name, (columns, rows) in setup_rows.items()
        }

        def normal(rows):
            return sorted(
                tuple(None if x in (None, "\\N") else str(x) for x in row) for row in rows
            )

        results = {}
        with engines.connect("duckdb") as duck, engines.connect("datafusion") as fusion:
            for statement in statements.values():
                duck.execute(statement)
                fusion.execute(statement)
            chdb_session = session.Session()
            chdb_session.query(
                "SET join_use_nulls = 1"
            )  # ClickHouse's default joins give 0, not NULL
            for name, (columns, rows) in setup_rows.items():
                chdb_session.query(f"DROP TABLE IF EXISTS {name}")
                types = ", ".join(f"{c.strip()} Nullable(Int64)" for c in columns.split(","))
                chdb_session.query(
                    f"CREATE TABLE {name} ENGINE = Memory AS SELECT * FROM values('{types}', {rows})"
                )
            runs = {
                "original": lambda: duck.execute(tree.sql("duckdb")),
                "duckdb": lambda: duck.execute(rewritten.sql("duckdb")),
                "datafusion": lambda: fusion.execute(rewritten.sql("datafusion")),
                "chdb": lambda: [
                    tuple(line.split("\t"))
                    for line in str(
                        chdb_session.query(rewritten.sql("clickhouse"), "TabSeparated")
                    ).splitlines()
                ],
            }
            for name, run in runs.items():
                try:
                    results[name] = normal(run())
                except Exception as error:
                    results[name] = error
        return results, rewritten

    def test_every_aggregate_ignores_a_key_without_matching_rows(self):
        query = (
            "SELECT o.k, (SELECT COUNT(1) FROM t WHERE t.k = o.k), "
            "(SELECT SUM(CASE WHEN t.v > 5 THEN 1 ELSE 0 END) FROM t WHERE t.k = o.k), "
            "(SELECT SUM(COALESCE(t.v, 0)) FROM t WHERE t.k = o.k), "
            "(SELECT MAX('x') FROM t WHERE t.k = o.k), "
            "(SELECT COUNT(CASE WHEN t.v > 5 THEN 1 ELSE 0 END) FROM t WHERE t.k = o.k), "
            "(SELECT COUNT(DISTINCT t.v) FROM t WHERE t.k <= o.k), "
            "(SELECT SUM(1) FROM t WHERE t.k = o.k) FROM o"
        )
        results, rewritten = self.run_all(
            {"o": ("k", "(1), (2), (3)"), "t": ("k, v", "(1, 10), (1, 2), (2, NULL)")},
            query,
            decorrelate_aggregate_scalar_subqueries,
        )
        self.assertIn("__d0", rewritten.sql("postgres"))
        expected = results["original"]
        self.assertIn(("3", "0", None, None, None, "0", "2", None), expected)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name):
                self.assertEqual(results[name], expected)

    def test_several_rows_under_a_hoisted_subquery_raise(self):
        query = (
            "SELECT o.k, (SELECT COUNT(*) FROM t WHERE t.k = o.k AND "
            "t.v > o.k + (SELECT n FROM h)) FROM o"
        )
        unique = {"o": ("k", "(1), (2)"), "t": ("k, v", "(1, 10), (2, 1)"), "h": ("n", "(5)")}
        results, _ = self.run_all(unique, query, decorrelate_aggregate_scalar_subqueries)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name, case="one row"):
                self.assertEqual(results[name], results["original"])
        duplicated = {**unique, "h": ("n", "(5), (7)")}
        results, _ = self.run_all(duplicated, query, decorrelate_aggregate_scalar_subqueries)
        self.assertIsInstance(results["original"], Exception)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name, case="two rows"):
                self.assertIsInstance(results[name], Exception)
                self.assertIn("scalar subquery returned 2 rows", str(results[name]))

    def test_keys_the_outer_query_filters_out_are_not_evaluated(self):
        def chain(tree):
            return decorrelate_aggregate_scalar_subqueries(
                aggregate_correlated_scalar_subqueries(tree)
            )

        data = {
            "o": ("k, f", "(1, 1), (2, 1), (3, 0)"),
            "p": ("k, f", "(1, 1), (2, 0), (3, 1)"),
            "dup": ("k, v", "(1, 10), (2, 20), (2, 21), (3, 30), (3, 31)"),
        }
        queries = {
            "where": "SELECT o.k, (SELECT v FROM dup WHERE dup.k = o.k) FROM o WHERE o.k = 1",
            "join where": (
                "SELECT o.k, (SELECT v FROM dup WHERE dup.k = o.k) FROM o JOIN p ON p.k = o.k "
                "WHERE p.f = 1 AND o.k < 2"
            ),
            "join on": (
                "SELECT o.k FROM o JOIN p ON p.k = o.k AND p.f = 1 AND o.k = 1 "
                "AND p.k = (SELECT v - 9 FROM dup WHERE dup.k = o.k)"
            ),
        }
        for case, query in queries.items():
            results, rewritten = self.run_all(data, query, chain)
            self.assertIn("__d0", rewritten.sql("postgres"), case)
            self.assertNotIsInstance(results["original"], Exception, case)
            for name in ("duckdb", "datafusion", "chdb"):
                with self.subTest(engine=name, case=case):
                    self.assertEqual(results[name], results["original"])

    def test_a_filter_the_key_query_cannot_apply_is_declined_when_the_value_can_raise(self):
        query = (
            "SELECT o.k FROM o JOIN p ON p.k = (SELECT CAST(MAX(t.v) AS INT) FROM t WHERE t.k = o.k) "
            "JOIN q ON q.k = o.k WHERE q.f = 1"
        )
        tree = sqlglot.parse_one(query, read="postgres")
        self.assertEqual(decorrelate_aggregate_scalar_subqueries(tree).sql(), tree.sql())

    def test_an_unqualified_star_in_the_block_declines(self):
        query = "SELECT * FROM o WHERE o.x > (SELECT AVG(t.v) FROM t WHERE t.k = o.k)"
        tree = sqlglot.parse_one(query, read="postgres")
        self.assertEqual(decorrelate_aggregate_scalar_subqueries(tree).sql(), tree.sql())
        qualified = sqlglot.parse_one(query.replace("SELECT *", "SELECT o.*"), read="postgres")
        self.assertIn("__d0", decorrelate_aggregate_scalar_subqueries(qualified).sql())

    def test_anything_that_can_raise_declines_when_a_filter_is_unapplied(self):
        template = (
            "SELECT o.k FROM o JOIN p ON p.k = (SELECT {value} FROM t WHERE {condition}) "
            "JOIN q ON q.k = o.k WHERE q.f = 1"
        )
        raising = (
            ("MAX(t.v)", "t.d <= CAST(o.s AS DATE)"),
            ("MAX(t.v)", "t.v / o.n > 1"),
            ("MAX(t.v)", "t.k = o.k AND t.v + o.n > 1"),
            ("MAX(STRPTIME(t.s, '%Y'))", "t.k = o.k"),
            ("MAX(LN(t.v))", "t.k = o.k"),
            ("MAX(SUBSTRING(t.s, 1, 2))", "t.k = o.k"),
            ("MAX(t.v)", "SUBSTRING(t.s, 1, 2) = o.s"),
        )
        for value, condition in raising:
            with self.subTest(value=value, condition=condition):
                tree = sqlglot.parse_one(
                    template.format(value=value, condition=condition), read="duckdb"
                )
                self.assertEqual(decorrelate_aggregate_scalar_subqueries(tree).sql(), tree.sql())
        for value, condition in (
            ("SUM(CASE WHEN t.v > 1 THEN COALESCE(t.v, 0) ELSE 0 END)", "t.d <= o.d AND t.k = o.k"),
            ("COUNT(*)", "t.k = o.k OR t.v IS NULL"),
        ):
            with self.subTest(value=value, condition=condition, case="rewritten"):
                tree = sqlglot.parse_one(
                    template.format(value=value, condition=condition), read="duckdb"
                )
                self.assertIn("__d0", decorrelate_aggregate_scalar_subqueries(tree).sql())

    def test_a_filter_on_an_enclosing_querys_column_restricts_the_keys(self):
        def chain(tree):
            return decorrelate_aggregate_scalar_subqueries(
                aggregate_correlated_scalar_subqueries(tree)
            )

        query = (
            "SELECT a.b, (SELECT COUNT(*) FROM p WHERE p.b = a.b AND "
            "(SELECT v FROM d WHERE d.k = p.k) > 1) FROM a WHERE a.b = 1"
        )
        data = {
            "a": ("b", "(1), (2)"),
            "p": ("b, k", "(1, 1), (2, 2)"),
            "d": ("k, v", "(1, 5), (2, 6), (2, 7)"),
        }
        results, rewritten = self.run_all(data, query, chain)
        self.assertIn("__d", rewritten.sql("postgres"))
        self.assertNotIsInstance(results["original"], Exception)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name):
                self.assertEqual(results[name], results["original"])

    def test_an_enclosing_filter_that_is_not_an_equality_is_declined_when_the_value_can_raise(self):
        query = (
            "SELECT (SELECT COUNT(*) FROM p WHERE p.b <= a.b AND "
            "(SELECT v FROM d WHERE d.k = p.k) > 1) FROM a"
        )
        tree = aggregate_correlated_scalar_subqueries(sqlglot.parse_one(query, read="postgres"))
        self.assertNotIn("__d", decorrelate_aggregate_scalar_subqueries(tree).sql())

    def test_a_declined_enclosing_subquery_keeps_its_uncorrelated_subquery_in_place(self):
        queries = (
            "SELECT o.k, (SELECT COUNT(*) FROM t WHERE t.k = o.k AND t.v > o.k + (SELECT n FROM h)) "
            "FROM o GROUP BY o.k",
            "SELECT o.k FROM o JOIN p ON p.k = (SELECT CAST(MAX(t.v) AS INT) FROM t "
            "WHERE t.k = o.k AND t.v > o.k + (SELECT n FROM h)) JOIN q ON q.k = o.k WHERE q.f = 1",
        )
        for query in queries:
            tree = sqlglot.parse_one(query, read="postgres")
            self.assertEqual(decorrelate_aggregate_scalar_subqueries(tree).sql(), tree.sql())

    def test_a_filter_on_another_correlated_subquery_is_not_dropped(self):
        def chain(tree):
            return decorrelate_aggregate_scalar_subqueries(
                aggregate_correlated_scalar_subqueries(tree)
            )

        data = {
            "o": ("k, f", "(1, 1), (2, 0)"),
            "p": ("k, f", "(1, 1), (2, 5)"),
            "dup": ("k, v", "(1, 10), (2, 20), (2, 21)"),
        }
        query = (
            "SELECT o.k, (SELECT d.v FROM dup AS d WHERE d.k = o.k) FROM o "
            "WHERE o.f = (SELECT MAX(p.f) FROM p WHERE p.k = o.k)"
        )
        results, _ = self.run_all(data, query, chain)
        self.assertNotIsInstance(results["original"], Exception)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name):
                self.assertEqual(results[name], results["original"])

    def test_mixed_case_and_quoted_identifiers_are_kept(self):
        data = {
            "Audit": ("BatchID", "(1), (2), (3)"),
            "DimCustomer": ("BatchID, v", "(1, 10), (2, 20), (2, 21)"),
        }
        query = (
            "SELECT a.BatchID, (SELECT COUNT(*) FROM DimCustomer d WHERE d.BatchID <= a.BatchID), "
            "(SELECT SUM(d.v) FROM DimCustomer AS d WHERE d.BatchID = a.BatchID) FROM Audit AS a"
        )
        results, rewritten = self.run_all(data, query, decorrelate_aggregate_scalar_subqueries)
        self.assertIn("a.BatchID AS k0", rewritten.sql("postgres"))
        self.assertIn("a.BatchID IS NOT DISTINCT FROM", rewritten.sql("postgres"))
        self.assertNotIsInstance(results["original"], Exception)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name):
                self.assertEqual(results[name], results["original"])
        quoted = {"o": ('k, "order"', "(1, 5), (2, 6)"), "t": ('"order", v', "(5, 1), (5, 2)")}
        query = 'SELECT o.k, (SELECT SUM(t.v) FROM t WHERE t."order" <= o."order") FROM o'
        results, rewritten = self.run_all(quoted, query, decorrelate_aggregate_scalar_subqueries)
        self.assertIn('o."order" AS k0', rewritten.sql("postgres"))
        self.assertNotIsInstance(results["original"], Exception)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name, case="quoted"):
                self.assertEqual(results[name], results["original"])

    def test_a_comma_join_outer_block_keeps_its_sources_visible(self):
        data = {"o": ("k", "(1), (2)"), "p": ("k", "(1), (2)"), "t": ("k", "(1), (1), (2)")}
        query = (
            "SELECT o.k, p.k, (SELECT COUNT(*) FROM t WHERE t.k <= o.k) FROM o, p WHERE p.k = o.k"
        )
        results, rewritten = self.run_all(data, query, decorrelate_aggregate_scalar_subqueries)
        self.assertIn("__d0", rewritten.sql("postgres"))
        self.assertNotIn("FROM o, p", rewritten.sql("postgres"))
        self.assertNotIsInstance(results["original"], Exception)
        for name in ("duckdb", "datafusion", "chdb"):
            with self.subTest(engine=name):
                self.assertEqual(results[name], results["original"])

    def test_statements_that_outgrow_the_filter_copies_keep_their_rows(self):
        data = {
            "o": ("k, f, v", "(1, 1, 2), (2, 1, 0), (NULL, 1, 1), (3, 1, 5), (9, 1, 1), (1, 2, 9)"),
            "t": (
                "k, f, v",
                "(1, 0, 1), (1, 1, NULL), (2, 0, 4), (2, 3, 4), (3, 4, 5), (NULL, 2, 7)",
            ),
        }
        filters = [
            f"o.v >= (SELECT COUNT(t.v) FROM t WHERE t.k = o.k AND t.f <= {i})" for i in range(4)
        ] + ["o.v >= COALESCE((SELECT MAX(t.v) FROM t WHERE t.k = o.k), 0)"]
        for join, expected in (
            ("", {("-1", "1"), ("1", "2"), ("3", "5"), ("9", "1")}),
            (
                "JOIN t AS p ON p.v = (SELECT MAX(t.v) FROM t WHERE t.k = o.k) ",
                {("1", "2"), ("3", "5")},
            ),
        ):
            query = f"SELECT COALESCE(o.k, -1), o.v FROM o {join}WHERE o.f = 1 AND {' AND '.join(filters)}"
            results, rewritten = self.run_all(data, query, decorrelate_aggregate_scalar_subqueries)
            # Each key query must retain the plain filter and account for an empty join.
            guard = " AND EXISTS(SELECT 1 FROM t AS p)" if join else ""
            keys = f"(SELECT DISTINCT o.k AS k0 FROM o WHERE o.f = 1{guard})"
            self.assertEqual(rewritten.sql("postgres").count(keys), 6 if join else 5)
            self.assertNotIsInstance(results["original"], Exception)
            for name in ("duckdb", "datafusion", "chdb"):
                with self.subTest(engine=name, join=bool(join)):
                    self.assertEqual(results[name], results["original"])
            with self.subTest(join=bool(join), case="rows"):
                self.assertEqual(set(results["original"]), expected)

    def test_aggregates_that_keep_nulls_are_left_alone(self):
        for value in ("ARRAY_AGG(t.v)", "JSON_ARRAYAGG(t.v)"):
            tree = sqlglot.parse_one(
                f"SELECT (SELECT {value} FROM t WHERE t.k <= o.k) FROM o", read="postgres"
            )
            self.assertEqual(decorrelate_aggregate_scalar_subqueries(tree).sql(), tree.sql())

    def test_a_subquery_the_decorrelation_leaves_alone_keeps_its_uncorrelated_subqueries(self):
        for tail in ("GROUP BY t.k", "LIMIT 1"):
            query = (
                "SELECT (SELECT COUNT(*) FROM t WHERE t.k = o.k AND t.v > o.k + (SELECT n FROM h) "
                f"{tail}) FROM o"
            )
            tree = sqlglot.parse_one(query, read="postgres")
            self.assertEqual(decorrelate_aggregate_scalar_subqueries(tree).sql(), tree.sql())


if __name__ == "__main__":
    unittest.main()
