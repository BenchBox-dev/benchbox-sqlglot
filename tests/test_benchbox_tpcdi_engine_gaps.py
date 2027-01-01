import datetime
import os
import tempfile
import unittest
import uuid

from sqlglot import ErrorLevel, exp, parse_one
from sqlglot.benchbox.compat import filtered_aggregates_to_conditional, inline_select_aliases
from sqlglot.benchbox.engine_rewrites import (
    cast_concat_operands_to_text,
    cast_time_to_text,
    cast_compared_dates,
    create_or_replace_table_to_drop_create,
    drop_temporary_view,
    drop_window_nulls_ordering,
    exact_decimal_quotients,
    ignore_nulls_to_running_group_max,
    insert_cte_inside_query,
    insert_select_cast_to_target,
    prejoin_distinct_range_lookups,
    interval_range_frames_to_day_offsets,
    lowercase_identifiers,
    materialize_filtered_source,
    range_windows_to_self_join,
    rebuild_table_keeping_definition,
    statement_timestamp_naive,
    strptime_to_ntz_parse,
    strftime_to_date_parts,
    temporary_table_to_table,
    temporary_view_names,
    timestamp_text_iso_cast,
    to_timestamp_text_to_cast,
    try_cast_empty_to_null,
    try_cast_to_cast,
    try_cast_to_pattern_check,
    unfold_scaled_integer_casts,
    update_alias_removal,
    year_range_frames_to_numeric_key,
)
from sqlglot.benchbox.rewrites import TABLE_COLUMN_ORDER, update_to_rebuild
from sqlglot.errors import UnsupportedError
from tests import engines

AUDIT_COLUMNS = {
    "MessageDateAndTime": "TIMESTAMP",
    "BatchID": "INTEGER",
    "MessageSource": "VARCHAR(30)",
    "MessageText": "VARCHAR(50)",
    "MessageType": "VARCHAR(12)",
    "MessageData": "VARCHAR(100)",
}
AUDIT_FROM = (
    "FROM (SELECT MAX(BatchID) AS BatchID FROM {table}) AS x CROSS JOIN "
    "(SELECT 'DimAccount' AS MessageSource, 'Row count' AS MessageText, COUNT(*) AS MessageData "
    "FROM (VALUES (1), (2)) AS dimaccount(id) UNION "
    "SELECT 'DimBroker' AS MessageSource, 'Row count' AS MessageText, COUNT(*) AS MessageData "
    "FROM (VALUES (1)) AS dimbroker(id)) AS y"
)
AUDIT_INSERT = (
    "INSERT INTO {table} SELECT CURRENT_TIMESTAMP AS MessageDateAndTime, "
    "CASE WHEN BatchID IS NULL THEN 0 ELSE BatchID END AS BatchID, "
    "MessageSource, MessageText, 'Validation' AS MessageType, MessageData " + AUDIT_FROM
)


def duckdb_to(dialect, func, sql, *args, **kwargs):
    return func(parse_one(sql, read="duckdb"), *args, dialect=dialect, **kwargs).sql(dialect)


def untouched(test, dialects, func, sql, *args, **kwargs):
    for dialect in dialects:
        with test.subTest(dialect=dialect, rewrite=func.__name__):
            tree = parse_one(sql, read="duckdb")
            test.assertEqual(
                func(tree, *args, dialect=dialect, **kwargs).sql(dialect), tree.sql(dialect)
            )


def idempotent(test, dialect, func, sql, *args, **kwargs):
    once = func(parse_one(sql, read="duckdb"), *args, dialect=dialect, **kwargs)
    twice = func(once, *args, dialect=dialect, **kwargs)
    test.assertEqual(twice.sql(dialect), once.sql(dialect))


class TestCedarDbRewrites(unittest.TestCase):
    def test_strftime_becomes_padded_extract_parts(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                strftime_to_date_parts,
                "SELECT CAST(strftime(d, '%Y%m%d') || CAST(a AS VARCHAR) AS BIGINT), "
                "strftime(ts, '%Y-%m-%d %H:%M:%S')",
            ),
            "SELECT CAST(LPAD(CAST(EXTRACT(YEAR FROM d) AS TEXT), 4, '0') || "
            "LPAD(CAST(EXTRACT(MONTH FROM d) AS TEXT), 2, '0') || "
            "LPAD(CAST(EXTRACT(DAY FROM d) AS TEXT), 2, '0') || CAST(a AS TEXT) AS BIGINT), "
            "LPAD(CAST(EXTRACT(YEAR FROM ts) AS TEXT), 4, '0') || '-' || "
            "LPAD(CAST(EXTRACT(MONTH FROM ts) AS TEXT), 2, '0') || '-' || "
            "LPAD(CAST(EXTRACT(DAY FROM ts) AS TEXT), 2, '0') || ' ' || "
            "LPAD(CAST(EXTRACT(HOUR FROM ts) AS TEXT), 2, '0') || ':' || "
            "LPAD(CAST(EXTRACT(MINUTE FROM ts) AS TEXT), 2, '0') || ':' || "
            "LPAD(CAST(CAST(FLOOR(EXTRACT(SECOND FROM ts)) AS BIGINT) AS TEXT), 2, '0')",
        )

    def test_strftime_keeps_its_place_inside_an_operator(self):
        self.assertEqual(
            duckdb_to("postgres", strftime_to_date_parts, "SELECT x = strftime(d, '%Y%m')"),
            "SELECT x = (LPAD(CAST(EXTRACT(YEAR FROM d) AS TEXT), 4, '0') || "
            "LPAD(CAST(EXTRACT(MONTH FROM d) AS TEXT), 2, '0'))",
        )

    def test_strftime_outside_the_contract_and_other_dialects_are_untouched(self):
        sql = "SELECT strftime(d, '%Y%m%d')"
        for unsupported in ("SELECT strftime(d, '%A')", "SELECT strftime(d, fmt)"):
            with self.subTest(unsupported):
                self.assertEqual(
                    duckdb_to("postgres", strftime_to_date_parts, unsupported),
                    parse_one(unsupported, read="duckdb").sql("postgres"),
                )
        untouched(self, ("duckdb", "trino", "spark", "starrocks"), strftime_to_date_parts, sql)
        idempotent(self, "postgres", strftime_to_date_parts, sql)

    def test_to_timestamp_text_becomes_a_cast_of_iso_text(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                to_timestamp_text_to_cast,
                "SELECT CAST(strptime(v, '%Y%m%d') AS DATE), strptime(w, '%Y%m%d-%H%M%S')",
            ),
            "SELECT CAST(CAST(SUBSTRING(v FROM 1 FOR 4) || '-' || SUBSTRING(v FROM 5 FOR 2) || '-' || "
            "SUBSTRING(v FROM 7 FOR 2) AS TIMESTAMP) AS DATE), "
            "CAST(SUBSTRING(w FROM 1 FOR 4) || '-' || SUBSTRING(w FROM 5 FOR 2) || '-' || "
            "SUBSTRING(w FROM 7 FOR 2) || ' ' || SUBSTRING(w FROM 10 FOR 2) || ':' || "
            "SUBSTRING(w FROM 12 FOR 2) || ':' || SUBSTRING(w FROM 14 FOR 2) AS TIMESTAMP)",
        )

    def test_to_timestamp_text_outside_the_contract_and_other_dialects_are_untouched(self):
        sql = "SELECT strptime(v, '%Y%m%d')"
        for unsupported in ("SELECT strptime(v, '%d%m%Y')", "SELECT strptime(v, '%Y%m')"):
            with self.subTest(unsupported):
                self.assertEqual(
                    duckdb_to("postgres", to_timestamp_text_to_cast, unsupported),
                    parse_one(unsupported, read="duckdb").sql("postgres"),
                )
        untouched(self, ("duckdb", "trino", "spark", "starrocks"), to_timestamp_text_to_cast, sql)
        idempotent(self, "postgres", to_timestamp_text_to_cast, sql)

    WINDOW_SQL = (
        "SELECT a, last_value(x IGNORE NULLS) OVER w AS x, last_value(y IGNORE NULLS) OVER w AS y, "
        "last_value(x IGNORE NULLS) OVER (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED "
        "PRECEDING AND CURRENT ROW) AS x2, lead(z) OVER (PARTITION BY g ORDER BY i) AS l "
        "FROM t WHERE k > 1 WINDOW w AS (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED "
        "PRECEDING AND CURRENT ROW)"
    )

    def test_ignore_nulls_becomes_a_running_group_maximum(self):
        running = (
            "OVER (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
        )
        expected = (
            "SELECT a, MAX(x) OVER (PARTITION BY g, __lv0) AS x, MAX(y) OVER (PARTITION BY g, __lv1) AS y, "
            "MAX(x) OVER (PARTITION BY g, __lv0) AS x2, LEAD(z) OVER (PARTITION BY g ORDER BY i) AS l "
            f"FROM (SELECT *, COUNT(x) {running} AS __lv0, COUNT(y) {running} AS __lv1 "
            "FROM t WHERE k > 1) AS t"
        )
        for dialect in ("postgres", "doris"):
            with self.subTest(dialect):
                rewritten = ignore_nulls_to_running_group_max(
                    parse_one(self.WINDOW_SQL, read="duckdb"), dialect=dialect
                ).sql(dialect)
                self.assertNotIn("IGNORE", rewritten)
                self.assertNotIn("WINDOW", rewritten)
                if dialect == "postgres":
                    self.assertEqual(rewritten, expected)
        idempotent(self, "postgres", ignore_nulls_to_running_group_max, self.WINDOW_SQL)

    def test_ignore_nulls_keeps_the_source_alias_and_qualified_columns(self):
        self.assertEqual(
            duckdb_to(
                "postgres",
                ignore_nulls_to_running_group_max,
                "SELECT s.a, last_value(s.x IGNORE NULLS) OVER (PARTITION BY s.g ORDER BY s.i ROWS "
                "BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS x FROM raw AS s WHERE s.k = 1",
            ),
            "SELECT s.a, MAX(s.x) OVER (PARTITION BY s.g, __lv0) AS x FROM (SELECT *, COUNT(s.x) OVER "
            "(PARTITION BY s.g ORDER BY s.i ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS __lv0 "
            "FROM raw AS s WHERE s.k = 1) AS s",
        )

    def test_ignore_nulls_in_a_derived_table_source_is_rewritten_too(self):
        frame = "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
        sql = (
            f"SELECT a, last_value(y IGNORE NULLS) OVER (PARTITION BY g ORDER BY i {frame}) AS y "
            f"FROM (SELECT a, g, i, last_value(x IGNORE NULLS) OVER (PARTITION BY g ORDER BY i {frame}) "
            "AS y FROM t) AS s"
        )
        for dialect in ("postgres", "doris"):
            with self.subTest(dialect):
                rewritten = duckdb_to(dialect, ignore_nulls_to_running_group_max, sql)
                self.assertNotIn("IGNORE", rewritten)
                self.assertEqual(rewritten.count("MAX("), 2)

    def test_ignore_nulls_outside_the_contract_and_other_dialects_are_untouched(self):
        frame = "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
        for sql in (
            "SELECT first_value(x IGNORE NULLS) OVER (ORDER BY i " + frame + ") FROM t",
            "SELECT last_value(x IGNORE NULLS) OVER (ORDER BY i) FROM t",
            "SELECT last_value(x IGNORE NULLS) OVER (ORDER BY i ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM t",
            "SELECT last_value(x IGNORE NULLS) OVER (PARTITION BY g " + frame + ") FROM t",
            "SELECT last_value(a.x IGNORE NULLS) OVER (ORDER BY a.i "
            + frame
            + ") FROM t a JOIN u ON TRUE",
            "SELECT g, last_value(x IGNORE NULLS) OVER (ORDER BY i "
            + frame
            + ") FROM t GROUP BY g, x, i",
            "SELECT last_value(x IGNORE NULLS) OVER (ORDER BY i "
            + frame
            + ") FROM (SELECT 1 AS x, 1 AS i)",
            f"SELECT *, last_value(x IGNORE NULLS) OVER (ORDER BY i {frame}) FROM t",
            f"SELECT t.*, last_value(x IGNORE NULLS) OVER (ORDER BY i {frame}) FROM t",
            f"SELECT * EXCLUDE (k), last_value(x IGNORE NULLS) OVER (ORDER BY i {frame}) FROM t",
        ):
            with self.subTest(sql):
                tree = parse_one(sql, read="duckdb")
                self.assertEqual(
                    ignore_nulls_to_running_group_max(tree, dialect="postgres").sql("postgres"),
                    tree.sql("postgres"),
                )
        untouched(
            self,
            ("duckdb", "trino", "spark", "starrocks"),
            ignore_nulls_to_running_group_max,
            self.WINDOW_SQL,
        )


class TestTrinoAndPrestoRewrites(unittest.TestCase):
    RANGE_QUERY = (
        "SELECT p, d, x, MAX(x) OVER w AS high, SUM(x) OVER w AS total, COUNT(*) OVER w AS size "
        "FROM {table} WINDOW w AS (PARTITION BY p ORDER BY d "
        "RANGE BETWEEN INTERVAL '{interval}' PRECEDING AND CURRENT ROW)"
    )

    def range_sql(self, table="t", interval="1 year -1 day"):
        tree = parse_one(self.RANGE_QUERY.format(table=table, interval=interval), read="duckdb")
        return interval_range_frames_to_day_offsets(tree).sql("trino")

    def test_mixed_interval_frame_becomes_a_day_offset(self):
        sql = self.range_sql()
        self.assertIn("COALESCE(DATE_DIFF('DAY', ", sql)
        self.assertIn("* INTERVAL '1' DAY PRECEDING", sql)
        self.assertNotIn("YEAR -1", sql.upper())
        once = interval_range_frames_to_day_offsets(parse_one(sql, read="trino")).sql("trino")
        self.assertEqual(once, sql)

    def test_frames_without_an_exact_day_offset_are_kept(self):
        over = "SELECT MAX(x) OVER (ORDER BY {order} RANGE BETWEEN {frame}) FROM t"
        year = "INTERVAL '1 year -1 day' PRECEDING AND CURRENT ROW"
        for order, frame in (
            ("d DESC", year),
            ("d, x", year),
            ("d", "INTERVAL '1 year' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '30 day' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '1 month -40 day' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '1 month 1 hour' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '1 year -1 day' PRECEDING AND INTERVAL '1 day' FOLLOWING"),
        ):
            with self.subTest(order=order, frame=frame):
                tree = parse_one(over.format(order=order, frame=frame), read="duckdb")
                self.assertEqual(interval_range_frames_to_day_offsets(tree), tree)

    @engines.requires_engine("trino")
    def test_day_offset_frames_match_duckdb_on_trino(self):
        import duckdb

        dates = (
            "2023-01-01", "2023-02-28", "2023-03-01", "2023-03-01", "2024-02-28", "2024-02-29",
            "2024-03-01", "2025-02-28", "2025-03-01", "2028-02-29", None,
        )  # fmt: skip
        values = ", ".join(
            f"({p}, {'CAST(NULL AS DATE)' if d is None else f'DATE {d!r}'}, {i})"
            for p in (1, 2)
            for i, d in enumerate(dates[p - 1 :])
        )
        table = f"memory.default.ranges_{uuid.uuid4().hex}"
        local = "ranges"
        with duckdb.connect() as reference, engines.connect("trino") as conn:
            reference.execute(f"CREATE TABLE {local} AS SELECT * FROM (VALUES {values}) t(p, d, x)")
            conn.execute(f"CREATE TABLE {table} AS SELECT * FROM (VALUES {values}) t(p, d, x)")
            try:
                for interval in ("1 year -1 day", "1 month 1 day"):
                    with self.subTest(interval):
                        query = self.RANGE_QUERY.format(table=local, interval=interval)
                        expected = reference.execute(query).fetchall()
                        actual = conn.execute(self.range_sql(table, interval))
                        self.assertEqual(
                            sorted((tuple(row) for row in actual), key=repr),
                            sorted(expected, key=repr),
                        )
            finally:
                conn.execute(f"DROP TABLE {table}")

    @engines.requires_engine("trino")
    def test_decimal_string_literals_keep_their_type_on_trino(self):
        literals = (
            "1.1", "1.2", "1.10", "-1.25", "+7", "0", "000", "0.05", "007.50", ".5", "5.",
            "90071992547409.91", "9" * 38, "." + "9" * 38,
        )  # fmt: skip
        values = "(VALUES (DECIMAL '1.1'), (DECIMAL '1.2'), (DECIMAL '1.1')) AS s(a)"
        queries = [f"SELECT DECIMAL '{x}', TYPEOF(DECIMAL '{x}')" for x in literals]
        queries += [
            f"SELECT a, COUNT(*) FROM {values} GROUP BY a ORDER BY a",
            f"SELECT DISTINCT a FROM {values} ORDER BY a",
            "SELECT DECIMAL '1.1' AS a UNION SELECT DECIMAL '1.2' ORDER BY a",
            "SELECT SUM(a) FROM (VALUES (DECIMAL '90071992547409.91'), (DECIMAL '0.02')) AS s(a)",
            "SELECT CAST('1.6' AS DECIMAL), CAST('1.66' AS DECIMAL(10, 1))",
        ]
        with engines.connect("trino") as conn:
            for query in queries:
                with self.subTest(query):
                    rendered = parse_one(query, read="trino").sql("trino")
                    source = [tuple(row) for row in conn.execute(query)]
                    self.assertEqual([tuple(row) for row in conn.execute(rendered)], source)

    def test_temporary_table_becomes_a_table(self):
        for dialect in ("trino", "presto"):
            with self.subTest(dialect):
                self.assertEqual(
                    duckdb_to(
                        dialect,
                        temporary_table_to_table,
                        "CREATE TEMPORARY TABLE staging AS SELECT 1 AS a",
                    ),
                    "CREATE TABLE staging AS SELECT 1 AS a",
                )
                self.assertEqual(
                    duckdb_to(dialect, temporary_table_to_table, "DROP TEMPORARY TABLE staging"),
                    "DROP TABLE staging",
                )
                self.assertEqual(
                    duckdb_to(dialect, temporary_table_to_table, "DROP TABLE staging"),
                    "DROP TABLE staging",
                )
        idempotent(self, "trino", temporary_table_to_table, "CREATE TEMPORARY TABLE s AS SELECT 1")

    def test_temporary_table_is_kept_for_other_dialects(self):
        untouched(
            self,
            ("duckdb", "postgres", "spark", "starrocks"),
            temporary_table_to_table,
            "CREATE TEMPORARY TABLE staging AS SELECT 1",
        )

    def test_non_temporary_statements_are_untouched(self):
        for sql in ("CREATE TABLE s AS SELECT 1", "CREATE VIEW v AS SELECT 1", "SELECT 1"):
            with self.subTest(sql):
                self.assertEqual(
                    duckdb_to("trino", temporary_table_to_table, sql),
                    parse_one(sql, read="duckdb").sql("trino"),
                )

    def test_iso_timestamp_text_gets_a_space(self):
        self.assertEqual(
            duckdb_to(
                "trino",
                timestamp_text_iso_cast,
                "SELECT CAST('2014-04-21T08:41:01' AS TIMESTAMP), "
                "TRY_CAST(nullif(actionts, '') AS TIMESTAMP), CAST(other AS TIMESTAMP), "
                "CAST('2014-04-21' AS TIMESTAMP), CAST('2014-04-21T08:41:01' AS VARCHAR), "
                "CAST(t.actionts AS TIMESTAMP)",
                columns=["ActionTS"],
            ),
            "SELECT CAST('2014-04-21 08:41:01' AS TIMESTAMP), "
            "TRY_CAST(REPLACE(NULLIF(actionts, ''), 'T', ' ') AS TIMESTAMP), CAST(other AS TIMESTAMP), "
            "CAST('2014-04-21' AS TIMESTAMP), CAST('2014-04-21T08:41:01' AS VARCHAR), "
            "CAST(REPLACE(t.actionts, 'T', ' ') AS TIMESTAMP)",
        )
        idempotent(
            self,
            "trino",
            timestamp_text_iso_cast,
            "SELECT CAST(a AS TIMESTAMP), CAST('2014-04-21T08:41:01' AS TIMESTAMP)",
            columns=["a"],
        )

    def test_iso_timestamp_text_is_left_for_other_dialects(self):
        untouched(
            self,
            ("duckdb", "presto", "spark", "postgres"),
            timestamp_text_iso_cast,
            "SELECT CAST('2014-04-21T08:41:01' AS TIMESTAMP), CAST(a AS TIMESTAMP)",
            columns=["a"],
        )

    COLUMNS = {
        "DimDate": {
            "SK": "BIGINT",
            "Name": "VARCHAR(20)",
            "Amount": "DECIMAL(15, 2)",
            "At": "TIMESTAMP",
        },
    }

    def test_insert_select_is_cast_to_the_column_types(self):
        self.assertEqual(
            duckdb_to(
                "presto",
                insert_select_cast_to_target,
                "INSERT INTO dimdate SELECT a, b AS n, c * 2, current_timestamp FROM s",
                self.COLUMNS,
            ),
            "INSERT INTO dimdate SELECT CAST(a AS BIGINT), CAST(b AS VARCHAR(20)) AS n, "
            "CAST(c * 2 AS DECIMAL(15, 2)), CAST(CURRENT_TIMESTAMP AS TIMESTAMP) FROM s",
        )

    def test_insert_select_uses_the_listed_columns_and_every_union_branch(self):
        self.assertEqual(
            duckdb_to(
                "presto",
                insert_select_cast_to_target,
                "INSERT INTO DimDate (Amount, Name) WITH c AS (SELECT 1 AS x, 'a' AS y) "
                "SELECT x, y FROM c UNION ALL SELECT CAST(w AS DECIMAL(15, 2)), NULL FROM u",
                self.COLUMNS,
            ),
            "INSERT INTO DimDate (Amount, Name) SELECT CAST(_c0 AS DECIMAL(15, 2)), "
            "CAST(_c1 AS VARCHAR(20)) FROM (WITH c AS (SELECT 1 AS x, 'a' AS y) "
            "SELECT x, y FROM c UNION ALL SELECT CAST(w AS DECIMAL(15, 2)), NULL FROM u) "
            "AS _insert_source(_c0, _c1)",
        )

    def test_trino_casts_only_the_audit_insert_projection(self):
        sql = AUDIT_INSERT.format(table="DImessages")
        columns = {"DImessages": AUDIT_COLUMNS}
        expected = (
            "INSERT INTO DImessages SELECT CAST(CURRENT_TIMESTAMP AS TIMESTAMP) AS MessageDateAndTime, "
            "CAST(CASE WHEN BatchID IS NULL THEN 0 ELSE BatchID END AS INTEGER) AS BatchID, "
            "CAST(MessageSource AS VARCHAR), CAST(MessageText AS VARCHAR), "
            "CAST('Validation' AS VARCHAR) AS MessageType, CAST(MessageData AS VARCHAR) "
            + AUDIT_FROM.format(table="DImessages")
        )
        self.assertEqual(duckdb_to("trino", insert_select_cast_to_target, sql, columns), expected)
        idempotent(self, "trino", insert_select_cast_to_target, sql, columns)

    def test_trino_casts_reordered_columns_without_recasting_matching_types(self):
        self.assertEqual(
            duckdb_to(
                "trino",
                insert_select_cast_to_target,
                "INSERT INTO DImessages (MessageData, MessageDateAndTime, BatchID) "
                "SELECT COUNT(*), CAST(CURRENT_TIMESTAMP AS TIMESTAMP), 0 FROM s",
                {"DImessages": AUDIT_COLUMNS},
            ),
            "INSERT INTO DImessages (MessageData, MessageDateAndTime, BatchID) "
            "SELECT CAST(COUNT(*) AS VARCHAR), CAST(CURRENT_TIMESTAMP AS TIMESTAMP), "
            "CAST(0 AS INTEGER) FROM s",
        )

    def test_trino_casts_after_distinct_set_operations_and_limits(self):
        columns = {"t": {"v": "VARCHAR(1)"}}
        for query in (
            "SELECT DISTINCT v FROM (VALUES ('ax'), ('ay'), ('ax')) AS s(v)",
            "SELECT 'ax' AS v UNION SELECT 'ay' UNION SELECT 'ax'",
            "SELECT v FROM (VALUES ('ax'), ('ay')) AS s(v) ORDER BY v LIMIT 1",
            "SELECT v FROM (VALUES ('ax'), ('ay')) AS s(v) GROUP BY 1",
        ):
            with self.subTest(query=query):
                sql = f"INSERT INTO t {query}"
                self.assertEqual(
                    duckdb_to("trino", insert_select_cast_to_target, sql, columns),
                    f"INSERT INTO t SELECT CAST(_c0 AS VARCHAR) FROM ({query}) AS _insert_source(_c0)",
                )
                idempotent(self, "trino", insert_select_cast_to_target, sql, columns)

    def test_trino_aligns_casts_to_the_set_result_not_its_operands(self):
        columns = {"t": {"v": "VARCHAR(10)"}}
        for query in (
            "SELECT NULL UNION ALL (VALUES (42))",
            "SELECT 1 AS v, 2 AS l UNION ALL CORRESPONDING SELECT 3 AS v, 4 AS r",
        ):
            with self.subTest(query=query):
                source = parse_one(f"INSERT INTO t {query}", read="trino")
                rewritten = insert_select_cast_to_target(source, columns, dialect="trino")
                self.assertEqual(
                    rewritten.sql("trino"),
                    f"INSERT INTO t SELECT CAST(_c0 AS VARCHAR) "
                    f"FROM ({source.expression.sql('trino')}) AS _insert_source(_c0)",
                )

    def test_trino_accepts_aliased_row_expansion_in_positional_set(self):
        source = parse_one(
            "INSERT INTO t SELECT (CAST(ROW(1, 2) AS ROW(x INTEGER, y INTEGER))).* AS (a, b) "
            "UNION ALL SELECT 3, 4",
            read="trino",
        )
        rewritten = insert_select_cast_to_target(
            source, {"t": {"a": "VARCHAR(1)", "b": "INTEGER"}}, dialect="trino"
        )
        self.assertEqual(
            rewritten.sql("trino"),
            f"INSERT INTO t SELECT CAST(_c0 AS VARCHAR), CAST(_c1 AS INTEGER) "
            f"FROM ({source.expression.sql('trino')}) AS _insert_source(_c0, _c1)",
        )

    def test_trino_casts_nested_bounded_varchar_without_truncating(self):
        rewritten = insert_select_cast_to_target(
            parse_one("INSERT INTO t SELECT ARRAY['ab']", read="trino"),
            {"t": {"a": "ARRAY<VARCHAR(1)>"}},
            dialect="trino",
        )
        self.assertEqual(
            rewritten.sql("trino"), "INSERT INTO t SELECT CAST(ARRAY['ab'] AS ARRAY(VARCHAR))"
        )

    @engines.requires_engine("trino")
    def test_char_targets_keep_native_length_checks_on_trino(self):
        from trino.exceptions import TrinoUserError

        table = f"insert_char_{uuid.uuid4().hex}"
        spec = {table: {"c": "CHAR(2)", "a": "ARRAY<CHAR(2)>"}}
        with engines.connect("trino") as conn:
            conn.execute(f"CREATE TABLE {table} (c CHAR(2), a ARRAY(CHAR(2)))")
            try:
                conn.execute(
                    duckdb_to(
                        "trino",
                        insert_select_cast_to_target,
                        f"INSERT INTO {table} SELECT 'a ', ARRAY['b  ']",
                        spec,
                    )
                )
                self.assertEqual(conn.execute(f"SELECT c, a FROM {table}"), [("a ", ["b "])])
                for values in ("'abc', ARRAY['a']", "'a', ARRAY['abc']"):
                    with (
                        self.subTest(values=values),
                        self.assertRaisesRegex(TrinoUserError, "Cannot truncate non-space"),
                    ):
                        conn.execute(
                            duckdb_to(
                                "trino",
                                insert_select_cast_to_target,
                                f"INSERT INTO {table} SELECT {values}",
                                spec,
                            )
                        )
            finally:
                conn.execute(f"DROP TABLE {table}")

    def test_trino_leaves_char_length_checks_to_the_insert(self):
        for target, expected in (
            ("CHAR(1)", "CAST('ab' AS VARCHAR)"),
            ("ARRAY<CHAR(1)>", "CAST(ARRAY['ab'] AS ARRAY(VARCHAR))"),
        ):
            value = "'ab'" if target == "CHAR(1)" else "ARRAY['ab']"
            with self.subTest(target):
                rewritten = insert_select_cast_to_target(
                    parse_one(f"INSERT INTO t SELECT {value}", read="trino"),
                    {"t": {"a": target}},
                    dialect="trino",
                )
                self.assertEqual(rewritten.sql("trino"), f"INSERT INTO t SELECT {expected}")

    def test_trino_rejects_positional_casts_of_posexplode(self):
        for query in (
            "SELECT POSEXPLODE(ARRAY(4))",
            "SELECT (POSEXPLODE(ARRAY(4)))",
            "SELECT POSEXPLODE(ARRAY(4)) AS (pos, value) UNION ALL SELECT 0, 9",
        ):
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "POSEXPLODE"):
                insert_select_cast_to_target(
                    parse_one(f"INSERT INTO t {query}", read="spark"),
                    {"t": {"pos": "VARCHAR(1)", "value": "INTEGER"}},
                    dialect="trino",
                )

    def test_trino_rejects_positional_set_with_wrong_projection_width(self):
        for query in (
            "SELECT 1, 2 UNION ALL SELECT 3, 4",
            "SELECT 1 UNION ALL SELECT 2, 3",
        ):
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "select gives 2"):
                insert_select_cast_to_target(
                    parse_one(f"INSERT INTO t {query}", read="trino"),
                    {"t": {"v": "VARCHAR(10)"}},
                    dialect="trino",
                )

    def test_insert_select_leaves_stars_values_and_other_statements(self):
        for sql in (
            "INSERT INTO DimDate SELECT * FROM s",
            "INSERT INTO DimDate VALUES (1, 'a', 1, NULL)",
            "SELECT a FROM s",
        ):
            with self.subTest(sql):
                self.assertEqual(
                    duckdb_to("presto", insert_select_cast_to_target, sql, self.COLUMNS),
                    parse_one(sql, read="duckdb").sql("presto"),
                )
        untouched(
            self,
            ("duckdb", "postgres"),
            insert_select_cast_to_target,
            "INSERT INTO DimDate SELECT a, b, c, d FROM s",
            self.COLUMNS,
        )
        idempotent(
            self,
            "presto",
            insert_select_cast_to_target,
            "INSERT INTO DimDate SELECT a, b, c, d FROM s",
            self.COLUMNS,
        )

    def test_insert_select_refuses_what_it_cannot_align(self):
        for sql, message in (
            ("INSERT INTO unknown SELECT a FROM s", "No columns"),
            ("INSERT INTO DimDate (nope) SELECT a FROM s", "no columns"),
            ("INSERT INTO DimDate SELECT a FROM s", "4 columns"),
        ):
            with self.subTest(sql), self.assertRaisesRegex(ValueError, message):
                insert_select_cast_to_target(
                    parse_one(sql, read="duckdb"), self.COLUMNS, dialect="presto"
                )

    @engines.requires_engine("trino")
    def test_audit_insert_executes_on_trino(self):
        table = f"di_messages_{uuid.uuid4().hex}"
        definitions = ", ".join(f"{name} {type_}" for name, type_ in AUDIT_COLUMNS.items())
        statement = duckdb_to(
            "trino",
            insert_select_cast_to_target,
            AUDIT_INSERT.format(table=table),
            {table: AUDIT_COLUMNS},
        )
        with engines.connect("trino") as conn:
            conn.execute(f"CREATE TABLE {table} ({definitions})")
            try:
                conn.execute(statement)
                conn.execute(
                    duckdb_to(
                        "trino",
                        insert_select_cast_to_target,
                        f"INSERT INTO {table} (MessageData, MessageType, MessageText, "
                        "MessageSource, BatchID, MessageDateAndTime) "
                        "SELECT COUNT(*), 'Validation', 'Rows reordered', 'Reordered', "
                        "42, CURRENT_TIMESTAMP FROM (VALUES (1)) AS s(id)",
                        {table: AUDIT_COLUMNS},
                    )
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT BatchID, MessageSource, MessageText, MessageType, MessageData, "
                        "typeof(MessageData) "
                        f"FROM {table} WHERE MessageDateAndTime IS NOT NULL ORDER BY MessageSource"
                    ),
                    [
                        (0, "DimAccount", "Row count", "Validation", "2", "varchar(100)"),
                        (0, "DimBroker", "Row count", "Validation", "1", "varchar(100)"),
                        (42, "Reordered", "Rows reordered", "Validation", "1", "varchar(100)"),
                    ],
                )
            finally:
                conn.execute(f"DROP TABLE {table}")

    @engines.requires_engine("trino")
    def test_casts_preserve_group_and_set_results_on_trino(self):
        from trino.exceptions import TrinoUserError

        table = f"insert_distinct_{uuid.uuid4().hex}"
        with engines.connect("trino") as conn:
            conn.execute(f"CREATE TABLE {table} (v VARCHAR(1), source_kind VARCHAR(8))")
            try:
                queries = (
                    "SELECT DISTINCT v, 'distinct' FROM (VALUES ('a '), ('a  '), ('a ')) AS s(v)",
                    "SELECT 'a ', 'union' UNION SELECT 'a  ', 'union' UNION SELECT 'a ', 'union'",
                    "SELECT v, CAST(COUNT(*) AS VARCHAR(8)) "
                    "FROM (VALUES ('a '), ('a  '), ('a ')) AS s(v) GROUP BY 1",
                    "SELECT NULL, 'values' UNION ALL (VALUES (7, 'values'))",
                    "SELECT 1 AS v, 'corr' AS source_kind, 2 AS l UNION ALL CORRESPONDING "
                    "SELECT 3 AS v, 'corr' AS source_kind, 4 AS r",
                    "SELECT (CAST(ROW(8, 'row') AS ROW(x INTEGER, y VARCHAR(3)))).* AS (v, source_kind) "
                    "UNION ALL SELECT 9, 'row'",
                    "SELECT (ROW(6, 'single')).* AS (v, source_kind)",
                )
                sources = [
                    parse_one(f"INSERT INTO {table} {query}", read="trino") for query in queries
                ]
                sources.extend(
                    parse_one(f"INSERT INTO {table} {query}", read=dialect)
                    for dialect, query in (
                        (
                            "duckdb",
                            "SELECT ROW_NUMBER() OVER (ORDER BY id) AS n, "
                            "'qualify' AS source_kind FROM (VALUES (1), (2)) AS s(id) QUALIFY n = 1",
                        ),
                        (
                            "duckdb",
                            "SELECT SUM(x) AS n, 'having' AS source_kind "
                            "FROM (VALUES (1), (2)) AS s(x) HAVING n > 2",
                        ),
                        (
                            "duckdb",
                            "SELECT x + 1 AS n, 'where' AS source_kind "
                            "FROM (VALUES (1), (2)) AS s(x) WHERE n = 3",
                        ),
                    )
                )
                for source in sources:
                    target = insert_select_cast_to_target(
                        source,
                        {table: {"v": "VARCHAR(1)", "source_kind": "VARCHAR(8)"}},
                        dialect="trino",
                    )
                    conn.execute(inline_select_aliases(target, copy=False).sql("trino"))
                for query in ("SELECT 'ab', 'overflow'", "SELECT DISTINCT 'ab', 'overflow'"):
                    with (
                        self.subTest(query=query),
                        self.assertRaisesRegex(
                            TrinoUserError, "Cannot truncate non-space characters"
                        ),
                    ):
                        conn.execute(
                            duckdb_to(
                                "trino",
                                insert_select_cast_to_target,
                                f"INSERT INTO {table} {query}",
                                {table: {"v": "NVARCHAR(1)", "source_kind": "VARCHAR(8)"}},
                            )
                        )
                self.assertEqual(
                    conn.execute(
                        f"SELECT source_kind, v, COUNT(*) FROM {table} "
                        "GROUP BY source_kind, v ORDER BY source_kind, v NULLS LAST"
                    ),
                    [
                        ("1", "a", 1),
                        ("2", "a", 1),
                        ("corr", "1", 1),
                        ("corr", "3", 1),
                        ("distinct", "a", 2),
                        ("having", "3", 1),
                        ("qualify", "1", 1),
                        ("row", "8", 1),
                        ("row", "9", 1),
                        ("single", "6", 1),
                        ("union", "a", 2),
                        ("values", "7", 1),
                        ("values", None, 1),
                        ("where", "3", 1),
                    ],
                )
            finally:
                conn.execute(f"DROP TABLE {table}")

    def test_current_timestamp_is_cast_to_a_naive_timestamp(self):
        for dialect in ("trino", "presto"):
            with self.subTest(dialect):
                self.assertEqual(
                    duckdb_to(
                        dialect,
                        statement_timestamp_naive,
                        "INSERT INTO DImessages SELECT current_timestamp, 1",
                    ),
                    "INSERT INTO DImessages SELECT CAST(CURRENT_TIMESTAMP AS TIMESTAMP), 1",
                )
        idempotent(self, "trino", statement_timestamp_naive, "SELECT current_timestamp")
        untouched(
            self,
            ("duckdb", "postgres", "spark", "starrocks"),
            statement_timestamp_naive,
            "SELECT current_timestamp",
        )

    def test_compared_date_literals_are_cast(self):
        self.assertEqual(
            duckdb_to(
                "trino",
                cast_compared_dates,
                "SELECT 1 FROM t WHERE EndDate = '9999-12-31' AND '1950-01-01' <> d.EffectiveDate "
                "AND EffectiveDate BETWEEN '2020-01-01' AND '2020-12-31' AND Name = '2020-01-01' "
                "AND EndDate = '9999-12-31 00:00' AND EndDate > CAST('2000-01-01' AS DATE)",
                ["enddate", "EffectiveDate"],
            ),
            "SELECT 1 FROM t WHERE EndDate = CAST('9999-12-31' AS DATE) AND "
            "CAST('1950-01-01' AS DATE) <> d.EffectiveDate AND EffectiveDate BETWEEN "
            "CAST('2020-01-01' AS DATE) AND CAST('2020-12-31' AS DATE) AND Name = '2020-01-01' "
            "AND EndDate = '9999-12-31 00:00' AND EndDate > CAST('2000-01-01' AS DATE)",
        )
        idempotent(
            self, "trino", cast_compared_dates, "SELECT 1 FROM t WHERE d = '2020-01-01'", ["d"]
        )
        untouched(
            self,
            ("duckdb", "presto", "postgres", "spark"),
            cast_compared_dates,
            "SELECT 1 FROM t WHERE d = '2020-01-01'",
            ["d"],
        )

    def test_range_frame_interval_is_a_quoted_interval_for_trino_and_presto(self):
        sql = (
            "SELECT d, max(h) OVER w AS hi FROM t WINDOW w AS (PARTITION BY s ORDER BY d RANGE "
            "BETWEEN INTERVAL '1 year -1 day' PRECEDING AND CURRENT ROW)"
        )
        rewritten = range_windows_to_self_join(parse_one(sql, read="duckdb"))
        for dialect in ("trino", "presto", "duckdb", "starrocks", "doris", "clickhouse"):
            with self.subTest(dialect):
                self.assertIn(
                    "cur.d - INTERVAL '1' YEAR + INTERVAL '1' DAY GROUP BY", rewritten.sql(dialect)
                )
        self.assertIn("INTERVAL '1 YEAR' + INTERVAL '1 DAY'", rewritten.sql("postgres"))
        self.assertNotIn("RANGE", rewritten.sql("trino"))


class TestStarRocksAndDorisRewrites(unittest.TestCase):
    def test_try_cast_becomes_cast_for_starrocks_only(self):
        sql = "SELECT TRY_CAST(nullif(v, '') AS DECIMAL(15, 5)), CAST(a AS INT)"
        self.assertEqual(
            duckdb_to("starrocks", try_cast_to_cast, sql),
            "SELECT CASE WHEN ABS(CAST(NULLIF(v, '') AS DECIMAL(15, 5))) < 10000000000 "
            "THEN CAST(NULLIF(v, '') AS DECIMAL(15, 5)) END, CAST(a AS INT)",
        )
        untouched(self, ("duckdb", "doris", "trino", "spark", "postgres"), try_cast_to_cast, sql)
        idempotent(self, "starrocks", try_cast_to_cast, sql)
        nested = parse_one("SELECT TRY_CAST(TRY_CAST(v AS INT) AS DECIMAL(9, 2))", read="duckdb")
        self.assertIsNone(try_cast_to_cast(nested, dialect="starrocks").find(exp.TryCast))

    def test_window_nulls_ordering_is_dropped_for_starrocks_only(self):
        sql = (
            "SELECT max(x) OVER (PARTITION BY a ORDER BY b), "
            "min(x) OVER (ORDER BY b DESC NULLS FIRST), "
            "arg_max(x, k) OVER w FROM t "
            "WINDOW w AS (PARTITION BY a ORDER BY b NULLS LAST)"
        )
        rendered = duckdb_to("starrocks", drop_window_nulls_ordering, sql)
        self.assertNotIn("CASE", rendered)
        self.assertNotIn("NULLS", rendered)
        self.assertEqual(
            duckdb_to(
                "starrocks",
                drop_window_nulls_ordering,
                "SELECT max(x) OVER (PARTITION BY a ORDER BY b NULLS LAST) FROM t ORDER BY k",
            ),
            "SELECT MAX(x) OVER (PARTITION BY a ORDER BY b) FROM t ORDER BY CASE WHEN k IS NULL THEN 1 ELSE 0 END, k",
        )
        untouched(self, ("duckdb", "doris", "trino", "postgres"), drop_window_nulls_ordering, sql)
        idempotent(self, "starrocks", drop_window_nulls_ordering, sql)

    UPDATE_SQL = (
        "UPDATE DimTrade AS t SET Status = st.name, Type = (SELECT max(x) FROM u WHERE u.id = t.id) "
        "FROM StatusType AS st WHERE t.TradeID = st.id AND t.IsCurrent"
    )

    def test_update_alias_is_replaced_by_the_table_name(self):
        self.assertEqual(
            duckdb_to("starrocks", update_alias_removal, self.UPDATE_SQL),
            "UPDATE DimTrade SET Status = st.name, "
            "Type = (SELECT MAX(x) FROM u WHERE u.id = DimTrade.id) "
            "FROM StatusType AS st WHERE DimTrade.TradeID = st.id AND DimTrade.IsCurrent",
        )
        doris = duckdb_to("doris", update_alias_removal, self.UPDATE_SQL)
        self.assertTrue(doris.startswith("UPDATE DimTrade SET "))
        self.assertIn("WHERE u.id = DimTrade.id)", doris)
        self.assertIn("WHERE DimTrade.TradeID = st.id AND DimTrade.IsCurrent", doris)
        untouched(
            self, ("duckdb", "trino", "postgres", "spark"), update_alias_removal, self.UPDATE_SQL
        )
        idempotent(self, "starrocks", update_alias_removal, self.UPDATE_SQL)

    def test_update_alias_is_kept_where_names_would_clash(self):
        for sql in (
            "UPDATE t AS a SET x = 1 FROM a WHERE t.id = a.id",
            "UPDATE t AS a SET x = 1 FROM u AS t WHERE a.id = t.id",
            "UPDATE t SET x = 1 WHERE id = 1",
            "SELECT 1",
        ):
            with self.subTest(sql):
                self.assertEqual(
                    duckdb_to("starrocks", update_alias_removal, sql),
                    parse_one(sql, read="duckdb").sql("starrocks"),
                )


class TestRebuildOfATableFromItself(unittest.TestCase):
    """``update_to_rebuild`` output reads the table it replaces, so it must not be dropped first."""

    UPDATE = "UPDATE t SET amount = amount + 1 WHERE id = 1"
    COLUMNS = {"t": {"id": "INT", "amount": "INT"}}

    def rebuild(self, dialect, table="t"):
        tree = parse_one(self.UPDATE.replace("UPDATE t ", f"UPDATE {table} "), read="duckdb")
        columns = {table.split(".")[-1]: self.COLUMNS["t"]}
        replaced = update_to_rebuild(tree, columns=columns)
        return create_or_replace_table_to_drop_create(replaced, dialect=dialect).sql(dialect)

    def test_the_table_is_read_before_anything_is_dropped(self):
        for dialect in ("duckdb", "postgres", "redshift", "sqlite", "spark", "presto", "trino"):
            with self.subTest(dialect):
                create, drop, rename = self.rebuild(dialect).split("; ")
                self.assertTrue(create.startswith("CREATE TABLE t__bb_rebuild AS SELECT "), create)
                self.assertIn(" FROM t", create)
                self.assertEqual(drop, "DROP TABLE IF EXISTS t")
                self.assertEqual(rename, "ALTER TABLE t__bb_rebuild RENAME TO t")

    def test_starrocks_swaps_and_doris_replaces(self):
        create, swap, drop = self.rebuild("starrocks").split("; ")
        self.assertTrue(create.startswith("CREATE TABLE t__bb_rebuild AS SELECT "), create)
        self.assertEqual(swap, "ALTER TABLE t SWAP WITH t__bb_rebuild")
        self.assertEqual(drop, "DROP TABLE t__bb_rebuild")
        create, replace = self.rebuild("doris").split("; ")
        self.assertTrue(create.startswith("CREATE TABLE t__bb_rebuild AS SELECT "), create)
        self.assertEqual(
            replace, "ALTER TABLE t REPLACE WITH TABLE t__bb_rebuild PROPERTIES ('swap' = 'false')"
        )

    def test_rename_keeps_the_qualifiers_the_engine_accepts(self):
        for dialect, renamed in (
            ("postgres", "t"),
            ("presto", "s.t"),
            ("spark", "s.t"),
            ("databricks", "s.t"),
        ):
            with self.subTest(dialect):
                _, drop, rename = self.rebuild(dialect, table="s.t").split("; ")
                self.assertEqual(drop, "DROP TABLE IF EXISTS s.t")
                self.assertEqual(rename, f"ALTER TABLE s.t__bb_rebuild RENAME TO {renamed}")

    def test_a_query_of_another_table_is_still_dropped_first(self):
        for sql in (
            "CREATE OR REPLACE TABLE t AS SELECT * FROM u",
            "CREATE OR REPLACE TABLE a.t AS SELECT * FROM b.t",
        ):
            with self.subTest(sql):
                statements = duckdb_to("spark", create_or_replace_table_to_drop_create, sql)
                self.assertTrue(statements.startswith("DROP TABLE IF EXISTS "), statements)
                self.assertNotIn("__bb_rebuild", statements)

    def test_a_read_in_a_subquery_or_cte_counts(self):
        for sql in (
            "CREATE OR REPLACE TABLE t AS SELECT * FROM u WHERE id IN (SELECT id FROM T)",
            "CREATE OR REPLACE TABLE t AS WITH c AS (SELECT * FROM t) SELECT * FROM c",
        ):
            with self.subTest(sql):
                tree = parse_one(sql, read="duckdb")
                statements = create_or_replace_table_to_drop_create(tree, dialect="postgres")
                self.assertTrue(
                    statements.sql("postgres").startswith("CREATE TABLE t__bb_rebuild"),
                    statements.sql("postgres"),
                )

    def test_a_dialect_without_a_safe_form_is_refused(self):
        for dialect in ("mysql", "clickhouse", "datafusion", "bigquery"):
            with self.subTest(dialect), self.assertRaises(ValueError):
                self.rebuild(dialect)

    def test_trino_keeps_create_or_replace(self):
        tree = parse_one(self.UPDATE, read="duckdb")
        self.assertEqual(
            update_to_rebuild(tree, columns=self.COLUMNS).sql("trino"),
            "CREATE OR REPLACE TABLE t AS SELECT t.id, "
            "CAST(CASE WHEN t.id = 1 THEN t.amount + 1 ELSE t.amount END AS INTEGER) AS amount FROM t",
        )

    def check_on(self, engine, table, create):
        with engines.connect(engine) as conn:
            conn.execute(create)
            try:
                conn.execute(f"INSERT INTO {table} VALUES (1, 10), (2, 20)")
                dialect = "spark" if engine == "pyspark" else engine
                for statement in self.rebuild(dialect, table=table).split("; "):
                    conn.execute(statement)
                self.assertEqual(
                    sorted(conn.execute(f"SELECT id, amount FROM {table}")), [(1, 11), (2, 20)]
                )
            finally:
                conn.execute(f"DROP TABLE IF EXISTS {table}")

    @engines.requires_engine("sqlite")
    def test_rows_survive_on_sqlite(self):
        self.check_on("sqlite", "t", "CREATE TABLE t (id INT, amount INT)")

    @engines.requires_engine("duckdb")
    def test_rows_survive_on_duckdb(self):
        self.check_on("duckdb", "t", "CREATE TABLE t (id INT, amount INT)")

    @engines.requires_engine("pyspark")
    def test_rows_survive_on_spark(self):
        table = f"rebuild_{uuid.uuid4().hex}"
        self.check_on("pyspark", table, f"CREATE TABLE {table} (id INT, amount INT) USING parquet")

    @engines.requires_engine("postgres")
    def test_rows_survive_on_postgres(self):
        table = f"rebuild_{uuid.uuid4().hex}"
        self.check_on("postgres", table, f"CREATE TABLE {table} (id INT, amount INT)")

    @engines.requires_engine("trino")
    def test_rows_survive_the_rename_form_on_trino(self):
        # Presto has no engine here; Trino runs the same DROP and RENAME statements.
        table = f"rebuild_{uuid.uuid4().hex}"
        self.check_on("trino", table, f"CREATE TABLE {table} (id INT, amount INT)")

    @engines.requires_engine("starrocks")
    def test_rows_survive_on_starrocks(self):
        self.check_on_mysql_wire("starrocks")

    @engines.requires_engine("doris")
    def test_rows_survive_on_doris(self):
        self.check_on_mysql_wire("doris")

    def check_on_mysql_wire(self, engine):
        database = f"rebuild_{uuid.uuid4().hex}"
        with engines.connect(engine) as conn:
            conn.execute(f"CREATE DATABASE {database}")
        try:
            table = f"{database}.t"
            self.check_on(
                engine,
                table,
                f"CREATE TABLE {table} (id INT, amount INT) DUPLICATE KEY (id) "
                "DISTRIBUTED BY HASH (id) BUCKETS 1 PROPERTIES ('replication_num' = '1')",
            )
        finally:
            with engines.connect(engine) as conn:
                conn.execute(f"DROP DATABASE {database} FORCE")


class TestNtzParseOnSpark(unittest.TestCase):
    QUERY = (
        "SELECT CAST(CAST(strptime(v, '%Y%m%d-%H%M%S') AS TIMESTAMP) AS VARCHAR) "
        "FROM {table} ORDER BY id"
    )
    # 02:30 on 2026-03-08 does not exist in America/New_York
    VALUES = "(1, '20260308-023000'), (2, '20260115-120000')"

    def rewritten(self, sql, dialect="spark"):
        return strptime_to_ntz_parse(parse_one(sql, read="duckdb"), dialect=dialect).sql(dialect)

    def test_formatted_parse_becomes_ntz_without_the_cast(self):
        self.assertEqual(
            self.rewritten("SELECT CAST(strptime(x, '%Y%m%d-%H%M%S') AS TIMESTAMP) FROM t"),
            "SELECT TO_TIMESTAMP_NTZ(x, 'yyyyMMdd-HHmmss') FROM t",
        )
        self.assertEqual(
            self.rewritten("SELECT CAST(strptime(x, '%Y%m%d') AS DATE) FROM t"),
            "SELECT CAST(TO_TIMESTAMP_NTZ(x, 'yyyyMMdd') AS DATE) FROM t",
        )

    def test_other_dialects_and_safe_parses_are_left_alone(self):
        for dialect, sql in (
            ("postgres", "SELECT strptime(x, '%Y%m%d') FROM t"),
            ("databricks", "SELECT strptime(x, '%Y%m%d') FROM t"),
            ("spark", "SELECT try_strptime(x, '%Y%m%d') FROM t"),
            ("spark", "SELECT strptime(x, '%Y-%m-%d %H:%M:%S%z') FROM t"),
            ("spark", "SELECT strptime(x, '%Y-%m-%d %Z') FROM t"),
        ):
            with self.subTest(dialect=dialect, sql=sql):
                tree = parse_one(sql, read="duckdb")
                self.assertEqual(strptime_to_ntz_parse(tree, dialect=dialect), tree)

    @engines.requires_engine("pyspark")
    def test_a_skipped_wall_clock_time_is_kept_on_spark(self):
        table = f"gap_{uuid.uuid4().hex}"
        with engines.connect("pyspark") as conn:
            zone = conn.execute("SET spark.sql.session.timeZone")[0][1]
            ansi = conn.execute("SET spark.sql.ansi.enabled")[0][1]
            conn.execute(f"CREATE TABLE {table} (id INT, v STRING) USING parquet")
            try:
                conn.execute("SET spark.sql.session.timeZone = America/New_York")
                conn.execute(f"INSERT INTO {table} VALUES {self.VALUES}")
                rows = conn.execute(self.rewritten(self.QUERY.format(table=table)))
                self.assertEqual(
                    [row[0] for row in rows], ["2026-03-08 02:30:00", "2026-01-15 12:00:00"]
                )
                conn.execute(f"INSERT INTO {table} VALUES (3, 'nonsense')")
                conn.execute("SET spark.sql.ansi.enabled = true")
                with self.assertRaises(Exception):
                    conn.execute(self.rewritten(self.QUERY.format(table=table)))
                conn.execute("SET spark.sql.ansi.enabled = false")
                rows = conn.execute(self.rewritten(self.QUERY.format(table=table)))
                self.assertIsNone(rows[2][0])
            finally:
                conn.execute(f"SET spark.sql.session.timeZone = {zone}")
                conn.execute(f"SET spark.sql.ansi.enabled = {ansi}")
                conn.execute(f"DROP TABLE {table}")


class TestYearRangeFramesToNumericKey(unittest.TestCase):
    QUERY = (
        "SELECT id, MAX(p) OVER w AS high, MIN(p) OVER w AS low, COUNT(*) OVER w AS size, "
        "MIN(d) OVER w AS first{extra} FROM {table} WINDOW w AS (PARTITION BY s ORDER BY d "
        "RANGE BETWEEN INTERVAL '{interval}' PRECEDING AND CURRENT ROW) ORDER BY id"
    )
    ARG_EXTREMES = (
        ", ARG_MAX(d, p * 100000 - (d - DATE '1800-01-01')) OVER w AS high_day"
        ", ARG_MIN(d, p * 100000 + (d - DATE '1800-01-01')) OVER w AS low_day"
    )

    @staticmethod
    def rows():
        rows = []
        for year in (1899, 1900, 1901, 1999, 2000, 2001, 2003, 2004, 2005):
            for month, day in ((1, 1), (2, 27), (2, 28), (2, 29), (3, 1), (3, 2), (12, 31)):
                try:
                    date = datetime.date(year, month, day)
                except ValueError:
                    continue
                for symbol in (1, 2):
                    price = None if (day + symbol) % 7 == 0 else (year * month + day * symbol) % 11
                    rows.append((symbol, date, price))
                    if day == 28:  # a tie on the key
                        rows.append((symbol, date, (year + symbol) % 11))
        rows += [(3, None, 5), (3, None, 7)]
        return [(s, d, p, i) for i, (s, d, p) in enumerate(rows)]

    COLUMNS = {"t": {"d": "DATE"}}
    HIGH = (
        "SELECT MAX(x) OVER (ORDER BY d RANGE BETWEEN INTERVAL '1 year -1 day' "
        "PRECEDING AND CURRENT ROW) FROM "
    )

    def rewritten(self, sql, columns=COLUMNS):
        tree = parse_one(sql, read="duckdb")
        return year_range_frames_to_numeric_key(tree, columns=columns).sql("postgres")

    def test_frame_becomes_a_constant_offset_over_a_numeric_key(self):
        for interval, offset in (("1 year -1 day", 371), ("2 year -1 day", 743)):
            sql = self.rewritten(self.QUERY.format(table="t", interval=interval, extra=""))
            self.assertIn(
                "ORDER BY CAST(EXTRACT(YEAR FROM d) * 372 + EXTRACT(MONTH FROM d) * 31 "
                f"+ EXTRACT(DAY FROM d) AS BIGINT) RANGE BETWEEN {offset} PRECEDING",
                sql,
            )
            self.assertNotIn("INTERVAL", sql)

    def test_other_frames_are_kept(self):
        over = "SELECT MAX(x) OVER (ORDER BY {order} RANGE BETWEEN {frame}) FROM t"
        year = "INTERVAL '1 year -1 day' PRECEDING AND CURRENT ROW"
        for order, frame in (
            ("d DESC", year),
            ("d, x", year),
            ("d", "INTERVAL '1 year' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '1 year -2 day' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '1 year 1 day' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '6 month -1 day' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '30 day' PRECEDING AND CURRENT ROW"),
            ("d", "INTERVAL '1 year -1 day' PRECEDING AND INTERVAL '1 day' FOLLOWING"),
        ):
            with self.subTest(order=order, frame=frame):
                tree = parse_one(over.format(order=order, frame=frame), read="duckdb")
                self.assertEqual(
                    year_range_frames_to_numeric_key(tree, columns={"t": {"d": "DATE"}}), tree
                )

    def test_only_a_key_known_to_be_a_date_is_rewritten(self):
        columns = {
            "t": {"d": "DATE"},
            "u": {"day": "DATE"},
            "moments": {"d": "TIMESTAMP"},
        }
        for source in (
            "t",
            "(SELECT d, x FROM t) AS s",
            "(SELECT d, x FROM t UNION ALL SELECT u.day AS d, 1 FROM u JOIN t ON TRUE) AS s",
        ):
            with self.subTest(source=source):
                self.assertIn("BETWEEN 371 PRECEDING", self.rewritten(self.HIGH + source, columns))
        for source in (
            "moments",
            "unknown",
            "(SELECT d, x FROM t UNION ALL SELECT d, x FROM moments) AS s",
            "t JOIN moments ON TRUE",
            "(SELECT d + INTERVAL '1 hour' AS d, x FROM t) AS s",
        ):
            with self.subTest(source=source):
                self.assertNotIn("371", self.rewritten(self.HIGH + source, columns))
        cast = self.HIGH.replace("ORDER BY d", "ORDER BY CAST(d AS DATE)") + "unknown"
        self.assertIn("BETWEEN 371 PRECEDING", self.rewritten(cast, columns))

    def check_on(self, engine, extra):
        import duckdb

        table = f"years_{uuid.uuid4().hex}"
        create = f"CREATE TABLE {table} (s INT, d DATE, p INT, id INT)"
        values = ", ".join(
            f"({s}, {'NULL' if d is None else f'DATE {str(d)!r}'}, {'NULL' if p is None else p}, {i})"
            for s, d, p, i in self.rows()
        )
        dialect = "duckdb" if engine == "duckdb" else "postgres"
        with duckdb.connect() as reference, engines.connect(engine) as conn:
            conn.execute(create)
            try:
                reference.execute(create)
                for connection in (reference, conn):
                    connection.execute(f"INSERT INTO {table} VALUES {values}")
                for interval in ("1 year -1 day", "2 year -1 day"):
                    with self.subTest(interval):
                        sql = self.QUERY.format(table=table, interval=interval, extra=extra)
                        tree = year_range_frames_to_numeric_key(
                            parse_one(sql, read="duckdb"), columns={table: {"d": "DATE"}}
                        )
                        expected = reference.execute(sql).fetchall()
                        actual = conn.execute(tree.sql(dialect))
                        self.assertEqual(
                            [tuple(str(v) for v in row) for row in actual],
                            [tuple(str(v) for v in row) for row in expected],
                        )
            finally:
                conn.execute(f"DROP TABLE {table}")

    @engines.requires_engine("duckdb")
    def test_matches_the_interval_frame_on_duckdb(self):
        self.check_on("duckdb", self.ARG_EXTREMES)

    @engines.requires_engine("cedardb")
    def test_matches_duckdb_on_cedardb(self):
        self.check_on("cedardb", self.ARG_EXTREMES)

    @engines.requires_engine("postgres")
    def test_matches_duckdb_on_postgres(self):
        self.check_on("postgres", "")


class TestRangeWindowRowIdsOnSpark(unittest.TestCase):
    SQL = (
        "SELECT d, MAX(x) OVER (PARTITION BY p ORDER BY d "
        "RANGE BETWEEN INTERVAL '1 day' PRECEDING AND CURRENT ROW) AS high FROM {table}"
    )
    ROWS = (
        "(1, DATE '2020-01-01', 5), (1, DATE '2020-01-02', 3), (1, DATE '2020-01-02', 3), "
        "(1, DATE '2020-01-05', 1), (2, DATE '2020-01-02', 9)"
    )

    def rewritten(self, dialect, table="t"):
        tree = parse_one(self.SQL.format(table=table), read="duckdb")
        return range_windows_to_self_join(tree, dialect=dialect).sql(dialect)

    def test_row_ids_are_ordered_for_spark_only(self):
        for dialect in ("spark", "databricks"):
            with self.subTest(dialect):
                self.assertIn("ROW_NUMBER() OVER (ORDER BY NULL) AS __rid", self.rewritten(dialect))
        for dialect in ("", "duckdb", "postgres", "clickhouse", "trino", "starrocks", "doris"):
            with self.subTest(dialect):
                self.assertIn("ROW_NUMBER() OVER () AS __rid", self.rewritten(dialect))

    @engines.requires_engine("pyspark")
    def test_duplicate_rows_survive_on_spark(self):
        table = f"ids_{uuid.uuid4().hex}"
        with engines.connect("pyspark") as conn:
            conn.execute(f"CREATE TABLE {table} (p INT, d DATE, x INT) USING parquet")
            try:
                conn.execute(f"INSERT INTO {table} VALUES {self.ROWS}")
                rows = conn.execute(self.rewritten("spark", table))
                self.assertEqual(sorted(high for _, high in rows), [1, 5, 5, 5, 9])
            finally:
                conn.execute(f"DROP TABLE {table}")


class TestTryCastPatternCheck(unittest.TestCase):
    """CedarDB has no ``pg_input_is_valid``; the pattern check must agree with DuckDB's ``TRY_CAST``."""

    TYPES = ("BIGINT", "DECIMAL(15, 5)", "DECIMAL(5, 5)")
    VALUES = (
        None, "", "  ", "abc", "12a", ".", "-", "+-1", "1..2", "1e", "e3",
        "0", "00", "1", "-1", "+12", " 42 ", "007", "1.", "1.5", "-1.5", "2.5", ".5", "-.5", "+.5",
        "00000000000000000000000012.5", "0.000005", "0.999999", "1.234565", "1.2345649999999",
        "1e3", "-1E3", "1.5e2", "1e99", "1e999", "1.46e0", "-1.46e0", "1.2345649e0",
        "9223372036854775807", "-9223372036854775808", "9223372036854775808",
        "99999999999999999999", "9999999999", "10000000000", "9999999999.999994",
        "9999999999.999999", "1" * 60,
    )  # fmt: skip

    def query(self, dialect, type_, table="t"):
        tree = parse_one(f"SELECT TRY_CAST(v AS {type_}) FROM {table} ORDER BY id", read="duckdb")
        return try_cast_to_pattern_check(tree).sql(dialect)

    def test_no_try_cast_or_input_check_is_left(self):
        for type_ in self.TYPES:
            with self.subTest(type_):
                sql = self.query("postgres", type_)
                self.assertNotIn("TRY_CAST", sql)
                self.assertNotIn("PG_INPUT_IS_VALID", sql.upper())

    def test_other_targets_are_refused(self):
        for type_ in ("DATE", "INT", "DOUBLE", "DECIMAL(38, 0)"):
            with self.subTest(type_), self.assertRaises(ValueError):
                self.query("postgres", type_)

    def test_plain_casts_are_untouched(self):
        sql = "SELECT CAST(v AS BIGINT) FROM t"
        self.assertEqual(try_cast_to_pattern_check(parse_one(sql)).sql("postgres"), sql)

    def check_on(self, engine):
        import duckdb

        table = f"checked_{uuid.uuid4().hex}"
        dialect = "duckdb" if engine == "duckdb" else "postgres"
        with duckdb.connect() as reference, engines.connect(engine) as conn:
            conn.execute(f"CREATE TABLE {table} (id INT, v VARCHAR(100))")
            try:
                reference.execute(f"CREATE TABLE {table} (id INT, v VARCHAR(100))")
                for i, value in enumerate(self.VALUES):
                    literal = "NULL" if value is None else f"'{value}'"
                    insert = f"INSERT INTO {table} VALUES ({i}, {literal})"
                    reference.execute(insert)
                    conn.execute(insert)
                for type_ in self.TYPES:
                    expected = reference.execute(
                        f"SELECT TRY_CAST(v AS {type_}) FROM {table} ORDER BY id"
                    ).fetchall()
                    actual = conn.execute(self.query(dialect, type_, table))
                    for value, (want,), (got,) in zip(self.VALUES, expected, actual):
                        with self.subTest(type=type_, value=value):
                            self.assertEqual(got, want)
            finally:
                conn.execute(f"DROP TABLE {table}")

    @engines.requires_engine("duckdb")
    def test_agrees_with_try_cast_on_duckdb(self):
        self.check_on("duckdb")

    @engines.requires_engine("duckdb")
    @engines.requires_engine("postgres")
    def test_agrees_with_duckdb_on_postgres(self):
        self.check_on("postgres")

    @engines.requires_engine("duckdb")
    @engines.requires_engine("cedardb")
    def test_agrees_with_duckdb_on_cedardb(self):
        self.check_on("cedardb")


class TestExactQuotientsWithin38Digits(unittest.TestCase):
    # The dividend is already DOUBLE by the time the quotient rewrite runs.
    SQL = (
        "SELECT CAST(CAST({x} AS DOUBLE) / NULLIF(CAST({y} AS DECIMAL(10, 2)), 0) "
        "AS DECIMAL(10, 2))"
    )
    CASES = (
        ("62.73", "3.60", "17.43"),
        ("1.71", "6.00", "0.29"),
        ("-62.73", "3.60", "-17.43"),
        ("1.00", "0.00", None),
    )

    def rewritten(self, dialect, x="62.73", y="3.60", **kwargs):
        tree = parse_one(self.SQL.format(x=x, y=y), read="duckdb")
        return exact_decimal_quotients(
            tree, decimal_scaled_integers=True, dialect=dialect, **kwargs
        ).sql(dialect or "duckdb")

    def test_precision_stays_within_38_for_trino_and_presto(self):
        for dialect in ("trino", "presto", "athena"):
            with self.subTest(dialect):
                sql = self.rewritten(dialect)
                self.assertNotIn("76", sql)
                self.assertIn("DECIMAL(38, 0)", sql)

    def test_other_dialects_keep_the_wider_quotient(self):
        for dialect in ("", "clickhouse", "datafusion"):
            with self.subTest(dialect):
                self.assertIn("76", self.rewritten(dialect))

    def test_scales_that_leave_no_quotient_digit_are_refused(self):
        with self.assertRaises(ValueError):
            self.rewritten("trino", operand_scale=36)

    @engines.requires_engine("trino")
    def test_quotients_are_exact_on_trino(self):
        with engines.connect("trino") as conn:
            for x, y, expected in self.CASES:
                with self.subTest(x=x, y=y):
                    ((value,),) = conn.execute(self.rewritten("trino", x, y))
                    self.assertEqual(None if value is None else str(value), expected)


class EngineTables:
    """Run statements in a database of their own on a MySQL-wire engine."""

    def database(self, engine):
        name = f"gaps_{uuid.uuid4().hex}"
        with engines.connect(engine) as conn:
            conn.execute(f"CREATE DATABASE {name}")
        self.addCleanup(self.drop_database, engine, name)
        return name

    def drop_database(self, engine, name):
        with engines.connect(engine) as conn:
            conn.execute(f"DROP DATABASE {name} FORCE")

    def create(self, conn, table, columns, values):
        key = columns.split()[0]
        conn.execute(
            f"CREATE TABLE {table} ({columns}) DUPLICATE KEY ({key}) "
            f"DISTRIBUTED BY HASH ({key}) BUCKETS 1 PROPERTIES ('replication_num' = '1')"
        )
        conn.execute(f"INSERT INTO {table} VALUES {values}")


class TestFilteredMaxByOrderingKey(EngineTables, unittest.TestCase):
    """An excluded row must not win because it holds the largest key."""

    SQL = (
        "SELECT t_id, "
        "arg_max(t_dts, cdc_dsn) FILTER (WHERE t_st_id IN ('CMPT', 'CNCL')) AS close_ts, "
        "arg_min(t_dts, cdc_dsn) FILTER (WHERE t_st_id IN ('CMPT', 'CNCL')) AS first_ts "
        "FROM {table} GROUP BY t_id"
    )
    COLUMNS = "t_id INT, t_dts VARCHAR(20), cdc_dsn INT, t_st_id VARCHAR(4)"
    # 1: the excluded rows hold the largest and smallest keys. 2: a NULL key. 3: a NULL value
    # holds the extreme keys. 4: no row passes the filter.
    ROWS = (
        "(1, 'low-excluded', 1, 'SBMT'), (1, 'kept-a', 2, 'CMPT'), (1, 'kept-b', 3, 'CNCL'), "
        "(1, 'high-excluded', 4, 'SBMT'), "
        "(2, 'null-key', NULL, 'CMPT'), (2, 'keyed', 5, 'CMPT'), "
        "(3, NULL, 1, 'CMPT'), (3, 'middle', 2, 'CMPT'), (3, NULL, 3, 'CMPT'), "
        "(4, 'pending', 1, 'SBMT')"
    )
    EXPECTED = [
        (1, "kept-b", "kept-a"),
        (2, "keyed", "keyed"),
        (3, "middle", "middle"),
        (4, None, None),
    ]

    def rewritten(self, dialect, table):
        tree = parse_one(self.SQL.format(table=table), read="duckdb")
        return filtered_aggregates_to_conditional(tree, dialect=dialect).sql(dialect)

    def test_the_key_of_an_excluded_row_is_null(self):
        for dialect in ("starrocks", "doris"):
            with self.subTest(dialect):
                self.assertIn(
                    "MAX_BY(IF(t_st_id IN ('CMPT', 'CNCL'), t_dts, NULL), "
                    "IF(t_st_id IN ('CMPT', 'CNCL') AND NOT t_dts IS NULL, cdc_dsn, NULL))",
                    self.rewritten(dialect, "t"),
                )

    @engines.requires_engine("duckdb")
    def test_matches_duckdb_filter(self):
        with engines.connect("duckdb") as conn:
            conn.execute(f"CREATE TABLE t ({self.COLUMNS})")
            conn.execute(f"INSERT INTO t VALUES {self.ROWS}")
            for sql in (self.SQL.format(table="t"), self.rewritten("duckdb", "t")):
                self.assertEqual(sorted(conn.execute(sql)), self.EXPECTED)

    def check_on(self, engine):
        table = f"{self.database(engine)}.TradeRaw"
        with engines.connect(engine) as conn:
            self.create(conn, table, self.COLUMNS, self.ROWS)
            self.assertEqual(sorted(conn.execute(self.rewritten(engine, table))), self.EXPECTED)

    @engines.requires_engine("starrocks")
    def test_on_starrocks(self):
        self.check_on("starrocks")

    @engines.requires_engine("doris")
    def test_on_doris(self):
        self.check_on("doris")


class TestTimeAsText(EngineTables, unittest.TestCase):
    """``DimTime.TimeValue`` is a string where the engine has no storable ``TIME``."""

    SQL = (
        "SELECT t.t_id, ct.SK_TimeID FROM {trades} AS t "
        "JOIN {times} AS ct ON ct.TimeValue = CAST(t.create_ts AS TIME)"
    )
    TIMES = "(0, '00:00:00'), (3723, '01:02:03'), (86399, '23:59:59')"
    TRADES = "(1, '2020-01-02 01:02:03'), (2, '2020-01-02 23:59:59'), (3, '2020-01-02 00:00:00')"
    EXPECTED = [(1, 3723), (2, 86399), (3, 0)]

    def rewritten(self, dialect, trades="trades", times="times"):
        tree = parse_one(self.SQL.format(trades=trades, times=times), read="duckdb")
        return cast_time_to_text(tree).sql(dialect)

    def test_no_cast_to_time_or_timestamp_is_left(self):
        for dialect in ("spark", "starrocks", "doris"):
            with self.subTest(dialect):
                sql = self.rewritten(dialect)
                self.assertIn("DATE_FORMAT(t.create_ts, ", sql)
                self.assertNotIn("CAST(", sql)

    def test_other_casts_and_time_literals_are_untouched(self):
        sql = "SELECT CAST('10:00:00' AS TIME), CAST(a AS TIMESTAMP), CAST(a AS DATE) FROM t"
        self.assertEqual(
            cast_time_to_text(parse_one(sql, read="duckdb")).sql("duckdb"),
            parse_one(sql, read="duckdb").sql("duckdb"),
        )

    def check_on(self, engine):
        database = self.database(engine)
        trades, times = f"{database}.trades", f"{database}.DimTime"
        with engines.connect(engine) as conn:
            self.create(conn, times, "SK_TimeID INT, TimeValue VARCHAR(16)", self.TIMES)
            self.create(conn, trades, "t_id INT, create_ts DATETIME", self.TRADES)
            self.assertEqual(
                sorted(conn.execute(self.rewritten(engine, trades, times))), self.EXPECTED
            )

    @engines.requires_engine("starrocks")
    def test_on_starrocks(self):
        self.check_on("starrocks")

    @engines.requires_engine("doris")
    def test_on_doris(self):
        self.check_on("doris")

    @engines.requires_engine("pyspark")
    def test_on_spark(self):
        suffix = uuid.uuid4().hex
        trades, times = f"trades_{suffix}", f"dimtime_{suffix}"
        with engines.connect("pyspark") as conn:
            conn.execute(f"CREATE TABLE {times} (SK_TimeID INT, TimeValue STRING) USING parquet")
            conn.execute(f"CREATE TABLE {trades} (t_id INT, create_ts TIMESTAMP) USING parquet")
            try:
                conn.execute(f"INSERT INTO {times} VALUES {self.TIMES}")
                typed = self.TRADES.replace("'2020", "TIMESTAMP '2020")
                conn.execute(f"INSERT INTO {trades} VALUES {typed}")
                rows = conn.execute(self.rewritten("spark", trades, times))
                self.assertEqual(sorted(rows), self.EXPECTED)
            finally:
                conn.execute(f"DROP TABLE {times}")
                conn.execute(f"DROP TABLE {trades}")


class TestConcatOfNonTextOnSpark(unittest.TestCase):
    SQL = (
        "SELECT concat('C_ID = ', customerid, ', C_TIER = ', tier, ', C_DOB = ', dob) FROM {table}"
    )

    def rewritten(self, table="c"):
        tree = parse_one(self.SQL.format(table=table), read="duckdb")
        return cast_concat_operands_to_text(tree).sql("spark")

    def test_operands_are_cast_once_and_literals_are_left(self):
        sql = self.rewritten()
        self.assertIn("COALESCE(CAST(tier AS STRING), '')", sql)
        self.assertNotIn("CAST('C_ID", sql)
        once = cast_concat_operands_to_text(parse_one(self.SQL.format(table="c"), read="duckdb"))
        self.assertEqual(cast_concat_operands_to_text(once).sql("spark"), sql)

    def test_operands_of_a_nested_concat_are_cast(self):
        tree = parse_one("SELECT concat('a', upper(concat(n, 'b'))) FROM t", read="duckdb")
        self.assertIn(
            "COALESCE(CAST(n AS STRING), '')", cast_concat_operands_to_text(tree).sql("spark")
        )

    @engines.requires_engine("pyspark")
    def test_under_ansi_mode(self):
        table = f"customers_{uuid.uuid4().hex}"
        with engines.connect("pyspark") as conn:
            ((previous,),) = [(row[1],) for row in conn.execute("SET spark.sql.ansi.enabled")]
            conn.execute(
                f"CREATE TABLE {table} (customerid BIGINT, tier INT, dob DATE) USING parquet"
            )
            conn.execute("SET spark.sql.ansi.enabled=true")
            try:
                conn.execute(f"INSERT INTO {table} VALUES (7, NULL, DATE '1900-01-02')")
                self.assertEqual(
                    conn.execute(self.rewritten(table)),
                    [("C_ID = 7, C_TIER = , C_DOB = 1900-01-02",)],
                )
            finally:
                conn.execute(f"DROP TABLE {table}")
                conn.execute(f"SET spark.sql.ansi.enabled={previous}")


class TestRebuildWithInSubquery(EngineTables, unittest.TestCase):
    """The incremental ``DimCustomer`` expiry, whose ``IN`` subquery Doris rejected."""

    UPDATE = (
        "UPDATE {customers} SET IsCurrent = false, "
        "EndDate = (SELECT batchdate FROM {batches} WHERE batchid = 2) "
        "WHERE IsCurrent AND CustomerID IN (SELECT customerid FROM {changes})"
    )
    COLUMNS = {"DimCustomer": {"CustomerID": "INT", "IsCurrent": "BOOLEAN", "EndDate": "DATE"}}

    def statements(self, dialect, customers="DimCustomer", batches="BatchDate", changes="changes"):
        sql = self.UPDATE.format(customers=customers, batches=batches, changes=changes)
        rebuilt = update_to_rebuild(
            parse_one(sql, read="duckdb"), columns=self.COLUMNS, dialect=dialect
        )
        return create_or_replace_table_to_drop_create(rebuilt, dialect=dialect).sql(dialect)

    def test_doris_names_the_column_inside_the_subquery(self):
        self.assertNotIn("__s(__k)", self.statements("doris"))
        self.assertIn("SELECT customerid AS __k FROM changes", self.statements("doris"))
        self.assertIn("AS __s(__k)", self.statements("starrocks"))

    def check_on(self, engine):
        database = self.database(engine)
        names = {
            "customers": f"{database}.DimCustomer",
            "batches": f"{database}.BatchDate",
            "changes": f"{database}.changes",
        }
        with engines.connect(engine) as conn:
            self.create(
                conn,
                names["customers"],
                "CustomerID INT, IsCurrent BOOLEAN, EndDate DATE",
                "(1, true, '9999-12-31'), (2, true, '9999-12-31'), (3, false, '2001-01-01')",
            )
            self.create(conn, names["batches"], "batchid INT, batchdate DATE", "(2, '2020-05-05')")
            self.create(conn, names["changes"], "customerid INT", "(1), (1), (3), (NULL)")
            for statement in self.statements(engine, **names).split("; "):
                conn.execute(statement)
            rows = conn.execute(
                f"SELECT CustomerID, IsCurrent, CAST(EndDate AS VARCHAR) "
                f"FROM {names['customers']} ORDER BY CustomerID"
            )
        self.assertEqual(
            [(key, bool(current), end) for key, current, end in rows],
            [(1, False, "2020-05-05"), (2, True, "9999-12-31"), (3, False, "2001-01-01")],
        )

    @engines.requires_engine("starrocks")
    def test_on_starrocks(self):
        self.check_on("starrocks")

    @engines.requires_engine("doris")
    def test_on_doris(self):
        self.check_on("doris")


class TestTryCastOfOutOfRangeDecimalOnStarRocks(EngineTables, unittest.TestCase):
    """The audit load casts text that does not fit; a strict insert must receive NULL."""

    SQL = "SELECT id, TRY_CAST(NULLIF(TRIM(v), '') AS DECIMAL(15, 5)) FROM {table}"
    CASES = (
        (None, None),
        ("", None),
        ("abc", None),
        (" 12 ", "12.00000"),
        ("12.345678", "12.34568"),
        ("9999999999.999994", "9999999999.99999"),
        ("9999999999.999995", None),
        ("10000000000", None),
        ("31557600000", None),
        ("-9999999999.999994", "-9999999999.99999"),
        ("-9999999999.999995", None),
        ("-10000000000", None),
        ("-31557600000", None),
        ("99999999999999999999999999999999999999999", None),
    )
    EXPECTED = [(i, expected) for i, (_, expected) in enumerate(CASES)]

    def values(self):
        return ", ".join(
            f"({i}, {'NULL' if value is None else repr(value)})"
            for i, (value, _) in enumerate(self.CASES)
        )

    def rows(self, result):
        return sorted((i, None if value is None else str(value)) for i, value in result)

    def rewritten(self, dialect, table):
        tree = parse_one(self.SQL.format(table=table), read="duckdb")
        return try_cast_to_cast(tree, dialect=dialect).sql(dialect)

    def test_only_decimal_targets_are_guarded(self):
        tree = parse_one(
            "SELECT TRY_CAST(a AS DECIMAL(15, 5)), TRY_CAST(b AS BIGINT), TRY_CAST(c AS DATE)",
            read="duckdb",
        )
        self.assertEqual(
            try_cast_to_cast(tree).sql("starrocks"),
            "SELECT CASE WHEN ABS(CAST(a AS DECIMAL(15, 5))) < 10000000000 "
            "THEN CAST(a AS DECIMAL(15, 5)) END, CAST(b AS BIGINT), CAST(c AS DATE)",
        )

    @engines.requires_engine("duckdb")
    def test_expected_values_are_duckdbs(self):
        with engines.connect("duckdb") as conn:
            conn.execute("CREATE TABLE src (id INT, v VARCHAR)")
            conn.execute(f"INSERT INTO src VALUES {self.values()}")
            self.assertEqual(self.rows(conn.execute(self.SQL.format(table="src"))), self.EXPECTED)

    @engines.requires_engine("starrocks")
    def test_strict_insert_on_starrocks(self):
        database = self.database("starrocks")
        with engines.connect("starrocks") as conn:
            self.create(conn, f"{database}.src", "id INT, v VARCHAR(100)", self.values())
            conn.execute(
                f"CREATE TABLE {database}.audit (id INT, x DECIMAL(15, 5)) DUPLICATE KEY (id) "
                "DISTRIBUTED BY HASH (id) BUCKETS 1 PROPERTIES ('replication_num' = '1')"
            )
            conn.execute(
                f"INSERT INTO {database}.audit {self.rewritten('starrocks', f'{database}.src')}"
            )
            self.assertEqual(
                self.rows(conn.execute(f"SELECT id, x FROM {database}.audit")), self.EXPECTED
            )


class TestScaledCastsOnDoris(EngineTables, unittest.TestCase):
    """Doris moves ``CAST`` inside ``CAST(x * 100 AS BIGINT) * 100000000`` and drops the fraction."""

    KEY = "date_diff('day', DATE '1800-01-01', d)"
    HIGH = f"CAST(high * 100 AS BIGINT) * 100000000 - {KEY}"
    LOW = f"CAST(low * 100 AS BIGINT) * 100000000 + {KEY}"
    SQL = f"SELECT s, arg_max(d, {HIGH}), arg_min(d, {LOW}) FROM {{table}} GROUP BY s"
    WINDOWED = (
        f"SELECT s, d, arg_max(d, {HIGH}) OVER w AS high_date, arg_min(d, {LOW}) OVER w AS low_date "
        "FROM {table} WINDOW w AS (PARTITION BY s ORDER BY d "
        "RANGE BETWEEN INTERVAL '1 year -1 day' PRECEDING AND CURRENT ROW)"
    )
    COLUMNS = "s VARCHAR(5), d DATE, high DECIMAL(8, 2), low DECIMAL(8, 2)"
    TYPES = {"m": {"s": "VARCHAR(5)", "d": "DATE", "high": "DECIMAL(8, 2)", "low": "DECIMAL(8, 2)"}}
    # The extreme price is on the second day and again on the third; dropping the fraction
    # makes every price of a symbol equal and picks the first day.
    ROWS = (
        "('A', '2020-01-02', 7.28, 7.51), ('A', '2020-01-03', 7.51, 7.28), "
        "('A', '2020-01-06', 7.51, 7.28), ('B', '2020-01-02', -7.51, -7.28), "
        "('B', '2020-01-03', -7.28, -7.51), ('B', '2020-01-06', -7.28, -7.51)"
    )

    # The incremental load reads the new rows beside the history of the fact table.
    COMBINED = (
        "WITH batch AS (SELECT s, d, high, low FROM {table} WHERE d > '2020-01-02'), "
        "history AS (SELECT f.s AS s, f.d AS d, f.high AS high, f.low AS low FROM {table} AS f "
        "WHERE f.d <= '2020-01-02'), "
        "combined AS (SELECT s, d, high, low FROM batch UNION ALL "
        "SELECT s, d, high, low FROM history) "
        f"SELECT s, arg_max(d, {HIGH}), arg_min(d, {LOW}) FROM combined GROUP BY s"
    )

    def test_a_union_is_typed_only_when_every_branch_is(self):
        self.assertIn("* 10000000000 AS BIGINT)", self.rewritten(self.COMBINED, "m"))
        sql = self.COMBINED.replace("f.high AS high", "f.high + 0.001 AS high")
        self.assertNotIn("high * 10000000000", self.rewritten(sql, "m"))

    def test_an_output_alias_that_shadows_a_column_is_not_typed(self):
        sql = (
            "SELECT s, AVG(high) AS high FROM {table} GROUP BY s "
            "ORDER BY CAST(high * 100 AS BIGINT) * 100000000"
        )
        self.assertNotIn("10000000000", self.rewritten(sql, "m"))
        passed_through = "SELECT high FROM {table} ORDER BY CAST(high * 100 AS BIGINT) * 100000000"
        self.assertIn("10000000000", self.rewritten(passed_through, "m"))

    def rewritten(self, sql, table, types=None):
        tree = parse_one(sql.format(table=table), read="duckdb")
        tree = range_windows_to_self_join(tree)
        return unfold_scaled_integer_casts(tree, columns=types or self.TYPES).sql("doris")

    def test_the_multiplier_moves_inside_only_when_the_cast_is_exact(self):
        sql = self.rewritten(self.SQL, "m")
        self.assertIn("CAST(high * 10000000000 AS BIGINT)", sql)
        self.assertIn("CAST(low * 10000000000 AS BIGINT)", sql)
        self.assertIn("CAST(prev.high * 10000000000 AS BIGINT)", self.rewritten(self.WINDOWED, "m"))
        for types in (
            {"m": {"high": "DECIMAL(8, 3)", "low": "DOUBLE"}},
            {"other": {"high": "DECIMAL(8, 2)", "low": "DECIMAL(8, 2)"}},
        ):
            with self.subTest(types):
                self.assertNotIn("10000000000", self.rewritten(self.SQL, "m", types))
        tree = parse_one(self.SQL.format(table="m"), read="duckdb")
        self.assertEqual(
            unfold_scaled_integer_casts(tree, columns=self.TYPES, dialect="starrocks"), tree
        )

    @engines.requires_engine("doris")
    def test_extremes_on_doris(self):
        database = self.database("doris")
        table = f"{database}.m"
        with engines.connect("doris") as conn:
            conn.execute(
                f"CREATE TABLE {table} ({self.COLUMNS}) DUPLICATE KEY (s) "
                "DISTRIBUTED BY HASH (s) BUCKETS 1 PROPERTIES ('replication_num' = '1')"
            )
            conn.execute(f"INSERT INTO {table} VALUES {self.ROWS}")
            rows = conn.execute(self.rewritten(self.SQL, table))
            self.assertEqual(
                sorted((s, str(high), str(low)) for s, high, low in rows),
                [("A", "2020-01-03", "2020-01-03"), ("B", "2020-01-03", "2020-01-03")],
            )
            combined = conn.execute(self.rewritten(self.COMBINED, table))
            self.assertEqual(
                sorted((s, str(high), str(low)) for s, high, low in combined),
                [("A", "2020-01-03", "2020-01-03"), ("B", "2020-01-03", "2020-01-03")],
            )
            windowed = conn.execute(self.rewritten(self.WINDOWED, table))
            self.assertEqual(
                sorted(
                    (s, str(high), str(low))
                    for s, d, high, low in windowed
                    if str(d) == "2020-01-06"
                ),
                [("A", "2020-01-03", "2020-01-03"), ("B", "2020-01-03", "2020-01-03")],
            )


class TestSparkRewrites(unittest.TestCase):
    INSERT_SQL = "INSERT INTO d (a, b) WITH c AS (SELECT 1 AS a, 2 AS b) SELECT a, b FROM c"
    EXPECTED = "INSERT INTO d (a, b) WITH c AS (SELECT 1 AS a, 2 AS b) SELECT a, b FROM c"

    def test_cte_stays_inside_the_insert_query(self):
        rewritten = insert_cte_inside_query(parse_one(self.INSERT_SQL, read="duckdb"))
        self.assertIsInstance(rewritten, exp.Command)
        self.assertEqual(rewritten.sql("spark"), self.EXPECTED)
        self.assertEqual(
            parse_one(self.INSERT_SQL, read="duckdb").sql("spark"),
            "WITH c AS (SELECT 1 AS a, 2 AS b) INSERT INTO d (a, b) SELECT a, b FROM c",
        )

    def test_cte_before_insert_is_moved_and_merged(self):
        self.assertEqual(
            duckdb_to(
                "spark",
                insert_cte_inside_query,
                "WITH c AS (SELECT 1 AS a) INSERT INTO d WITH e AS (SELECT a FROM c) SELECT a FROM e",
            ),
            "INSERT INTO d WITH c AS (SELECT 1 AS a), e AS (SELECT a FROM c) SELECT a FROM e",
        )
        self.assertEqual(
            duckdb_to(
                "spark",
                insert_cte_inside_query,
                "WITH c AS (SELECT 1 AS a) INSERT INTO d SELECT a FROM c UNION ALL SELECT a FROM c",
            ),
            "INSERT INTO d WITH c AS (SELECT 1 AS a) SELECT a FROM c UNION ALL SELECT a FROM c",
        )

    def test_insert_without_cte_other_statements_and_dialects_are_untouched(self):
        for sql in ("INSERT INTO d SELECT 1", "SELECT 1", "CREATE TABLE d AS SELECT 1"):
            with self.subTest(sql):
                self.assertEqual(
                    duckdb_to("spark", insert_cte_inside_query, sql),
                    parse_one(sql, read="duckdb").sql("spark"),
                )
        untouched(
            self,
            ("duckdb", "trino", "postgres", "starrocks"),
            insert_cte_inside_query,
            self.INSERT_SQL,
        )
        idempotent(self, "spark", insert_cte_inside_query, self.INSERT_SQL)

    def test_empty_text_casts_to_null(self):
        sql = (
            "SELECT CAST('' AS BIGINT), CAST('' AS DATE), CAST('' AS VARCHAR), CAST(x AS INT), "
            "CAST(nullif(x, '') AS INT), CAST(y AS DECIMAL(5, 2)), CAST(z AS INT), TRY_CAST(x AS INT), "
            "CAST(t.x AS TIMESTAMP)"
        )
        self.assertEqual(
            duckdb_to("spark", try_cast_empty_to_null, sql, columns=["X", "y"]),
            "SELECT CAST(NULL AS BIGINT), CAST(NULL AS DATE), CAST('' AS STRING), "
            "CAST(NULLIF(x, '') AS INT), CAST(NULLIF(x, '') AS INT), "
            "CAST(NULLIF(y, '') AS DECIMAL(5, 2)), CAST(z AS INT), TRY_CAST(x AS INT), "
            "CAST(NULLIF(t.x, '') AS TIMESTAMP_NTZ)",
        )
        untouched(self, ("duckdb", "trino", "postgres"), try_cast_empty_to_null, sql, columns=["x"])
        idempotent(self, "spark", try_cast_empty_to_null, sql, columns=["x"])

    def test_drop_table_of_a_temporary_view_becomes_drop_view(self):
        script = [
            parse_one("CREATE TEMPORARY TABLE staging AS SELECT 1", read="duckdb"),
            parse_one("CREATE TEMPORARY VIEW Other AS SELECT 1", read="duckdb"),
            parse_one("CREATE TABLE keep AS SELECT 1", read="duckdb"),
            parse_one("INSERT INTO keep SELECT 1", read="duckdb"),
        ]
        names = temporary_view_names(script)
        self.assertEqual(names, {"staging", "other"})
        for sql, expected in (
            ("DROP TABLE staging", "DROP VIEW staging"),
            ("DROP TABLE IF EXISTS Staging", "DROP VIEW IF EXISTS Staging"),
            ("DROP TABLE keep", "DROP TABLE keep"),
            ("DROP TABLE staging, keep", "DROP TABLE staging, keep"),
            ("DROP VIEW staging", "DROP VIEW staging"),
        ):
            with self.subTest(sql):
                self.assertEqual(duckdb_to("spark", drop_temporary_view, sql, names), expected)
        untouched(
            self, ("duckdb", "trino", "postgres"), drop_temporary_view, "DROP TABLE staging", names
        )
        idempotent(self, "spark", drop_temporary_view, "DROP TABLE staging", names)


class TestRewritesKeepRows(unittest.TestCase):
    def setUp(self):
        try:
            import duckdb
        except ImportError:
            self.skipTest("duckdb is not installed")
        self.connection = duckdb.connect()
        self.addCleanup(self.connection.close)

    def rows(self, setup, statement, check):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN")
        for sql in (*setup, statement):
            cursor.execute(sql)
        rows = sorted(cursor.execute(check).fetchall())
        cursor.execute("ROLLBACK")
        return rows

    def test_presto_insert_casts_outside_row_merging_operations(self):
        setup = (
            "CREATE TABLE s (a DOUBLE)",
            "INSERT INTO s VALUES (1.1), (1.2)",
            "CREATE TABLE d (a BIGINT)",
        )
        for sql in (
            "INSERT INTO d SELECT a FROM s GROUP BY 1",
            "INSERT INTO d SELECT DISTINCT a FROM s",
            "INSERT INTO d SELECT a FROM s WHERE a < 1.15 UNION SELECT a FROM s",
            "INSERT INTO d SELECT a FROM s INTERSECT SELECT a FROM s",
            "INSERT INTO d SELECT a FROM s EXCEPT SELECT a FROM s WHERE a > 1.15",
        ):
            with self.subTest(sql):
                rewritten = insert_select_cast_to_target(
                    parse_one(sql, read="duckdb"), {"d": {"a": "BIGINT"}}, dialect="presto"
                )
                self.assertEqual(
                    self.rows(setup, rewritten.sql("duckdb"), "SELECT a FROM d"),
                    self.rows(setup, sql, "SELECT a FROM d"),
                )

    def test_merged_with_clauses_keep_recursion(self):
        setup = ("CREATE TABLE d (n INT)",)
        recursive = "r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3)"
        for sql in (
            f"WITH RECURSIVE {recursive} INSERT INTO d WITH e AS (SELECT n FROM r) SELECT n FROM e",
            f"WITH c AS (SELECT 10 AS m) INSERT INTO d WITH RECURSIVE {recursive} "
            "SELECT n + m FROM r, c",
        ):
            with self.subTest(sql):
                rewritten = duckdb_to("spark", insert_cte_inside_query, sql)
                self.assertIn("WITH RECURSIVE", rewritten)
                self.assertEqual(
                    self.rows(setup, rewritten, "SELECT n FROM d"),
                    self.rows(setup, sql, "SELECT n FROM d"),
                )

    def test_merged_with_clauses_refuse_a_repeated_name(self):
        tree = parse_one(
            "WITH c AS (SELECT 1 AS a) INSERT INTO d WITH C AS (SELECT a FROM c) SELECT a FROM C",
            read="duckdb",
        )
        before = tree.sql("duckdb")
        with self.assertRaisesRegex(ValueError, "defined in both WITH clauses: c"):
            insert_cte_inside_query(tree, copy=False)
        self.assertEqual(tree.sql("duckdb"), before)

    def test_quoted_source_name_survives_the_running_maximum_wrap(self):
        setup = (
            'CREATE TABLE "My Table" (g INT, i INT, x INT)',
            'INSERT INTO "My Table" VALUES (1, 1, 5), (1, 2, NULL), (1, 3, 7)',
            'CREATE TABLE "MyTable" AS SELECT * FROM "My Table"',
        )
        window = (
            "LAST_VALUE({0}.x IGNORE NULLS) OVER (PARTITION BY {0}.g ORDER BY {0}.i "
            "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
        )
        for name, source in (
            ('"MyTable"', '"MyTable"'),
            ('"Order"', '"My Table" AS "Order"'),
            ('"Sub"', '(SELECT * FROM "My Table") AS "Sub"'),
        ):
            with self.subTest(source):
                sql = f"SELECT {name}.i, {window.format(name)} FROM {source}"
                rewritten = ignore_nulls_to_running_group_max(
                    parse_one(sql, read="duckdb"), dialect="postgres"
                )
                self.assertTrue(rewritten.sql("postgres").endswith(f"AS {name}"))
                self.assertEqual(
                    self.rows(setup, "SELECT 1", rewritten.sql("duckdb")),
                    self.rows(setup, "SELECT 1", sql),
                )

    def test_quoted_table_name_survives_update_alias_removal(self):
        setup = ('CREATE TABLE "MyTable" (a INT)', 'INSERT INTO "MyTable" VALUES (1), (2)')
        sql = 'UPDATE "MyTable" AS m SET a = m.a + 10 WHERE m.a > 1'
        rewritten = update_alias_removal(parse_one(sql, read="duckdb"), dialect="doris")
        self.assertIn("`MyTable`.a", rewritten.sql("doris"))
        check = 'SELECT a FROM "MyTable"'
        self.assertEqual(
            self.rows(setup, rewritten.sql("duckdb"), check), self.rows(setup, sql, check)
        )


class TestMaterializeFilteredSource(unittest.TestCase):
    STATEMENT = (
        "INSERT INTO out WITH fin AS (SELECT CAST(substring(value, 2, 10) AS DECIMAL(15, 2)) AS n, "
        "substring(value, 1, 1) AS k FROM FinWire WHERE rectype = 'FIN') "
        "SELECT f.n FROM fin AS f JOIN dim AS d ON d.k = f.k"
    )

    def rewrite(self, sql, **args):
        args.setdefault("tables", ["finwire"])
        statement = parse_one(sql, read="spark")
        return materialize_filtered_source(statement, **args).sql("spark")

    def test_splits_a_parenthesised_filter(self):
        create = self.rewrite(
            "INSERT INTO t SELECT CAST(v AS INT) FROM FinWire "
            "WHERE (rectype = 'FIN' AND RAND() > 0.5)"
        ).split("; ")[0]
        self.assertEqual(
            create,
            "CREATE TABLE __bb_filtered_finwire AS SELECT * FROM FinWire WHERE rectype = 'FIN'",
        )

    def test_stores_the_filtered_rows_before_the_casting_insert(self):
        self.assertEqual(
            self.rewrite(self.STATEMENT, table_format="delta").split("; "),
            [
                "CREATE TABLE __bb_filtered_finwire USING DELTA AS SELECT * FROM FinWire WHERE rectype = 'FIN'",
                "INSERT INTO out WITH fin AS (SELECT CAST(SUBSTRING(value, 2, 10) AS DECIMAL(15, 2)) AS n, "
                "SUBSTRING(value, 1, 1) AS k FROM __bb_filtered_finwire AS FinWire WHERE rectype = 'FIN') "
                "SELECT f.n FROM fin AS f JOIN dim AS d ON d.k = f.k",
                "DROP TABLE __bb_filtered_finwire",
            ],
        )

    def test_stores_one_table_per_filter_and_keeps_only_plain_conjuncts(self):
        statements = self.rewrite(
            "INSERT INTO t WITH a AS (SELECT CAST(w.v AS INT) AS x FROM FinWire AS w "
            "WHERE w.rectype = 'CMP' AND CAST(w.v AS INT) > 0 AND w.v IN (SELECT v FROM other)), "
            "b AS (SELECT CAST(v AS INT) AS x FROM FinWire WHERE rectype = 'SEC') "
            "SELECT x FROM a UNION ALL SELECT x FROM b"
        ).split("; ")

        self.assertEqual(
            [s for s in statements if s.startswith("CREATE")],
            [
                "CREATE TABLE __bb_filtered_finwire AS SELECT * FROM FinWire WHERE rectype = 'CMP'",
                "CREATE TABLE __bb_filtered_finwire_2 AS SELECT * FROM FinWire WHERE rectype = 'SEC'",
            ],
        )
        self.assertIn("FROM __bb_filtered_finwire AS w WHERE w.rectype = 'CMP'", statements[-3])

    def test_leaves_statements_it_cannot_prove_unchanged(self):
        unchanged = (
            "INSERT INTO t SELECT v FROM FinWire WHERE rectype = 'FIN'",
            "INSERT INTO t SELECT CAST(v AS INT) FROM FinWire",
            "INSERT INTO t SELECT CAST(v AS INT) FROM FinWire WHERE CAST(v AS INT) > 0",
            "INSERT INTO t SELECT CAST(v AS INT) FROM FinWire AS w JOIN d ON d.k = w.k WHERE w.rectype = 'FIN'",
            "INSERT INTO t SELECT CAST(v AS INT) FROM other WHERE rectype = 'FIN'",
            "INSERT INTO t WITH finwire AS (SELECT v FROM x) SELECT CAST(v AS INT) FROM finwire WHERE v > 0",
            "SELECT CAST(v AS INT) FROM FinWire WHERE rectype = 'FIN'",
            "INSERT INTO t SELECT CAST(b AS INT) FROM FinWire AS w(a, b) WHERE a = 'FIN'",
            "INSERT INTO t SELECT CAST(v AS INT) FROM FinWire WHERE RAND() < 0.5",
        )
        for sql in unchanged:
            with self.subTest(sql=sql):
                statement = parse_one(sql, read="spark")
                self.assertIs(materialize_filtered_source(statement, tables=["finwire"]), statement)
        other_dialect = parse_one(self.STATEMENT, read="spark")
        self.assertIs(
            materialize_filtered_source(other_dialect, dialect="duckdb", tables=["finwire"]),
            other_dialect,
        )

    def test_a_statement_sensitive_predicate_is_not_stored(self):
        rewritten = self.rewrite(
            "INSERT INTO t SELECT CAST(v AS INT) FROM FinWire "
            "WHERE rectype = 'FIN' AND d < CURRENT_TIMESTAMP"
        )
        create = rewritten.split("; ")[0]
        self.assertIn("WHERE rectype = 'FIN'", create)
        self.assertNotIn("CURRENT_TIMESTAMP", create)

    @engines.requires_engine("sail")
    def test_the_casting_insert_succeeds_on_sail(self):
        database = f"d_{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as scratch, engines.connect("sail") as conn:
            conn.execute(f"CREATE DATABASE {database} LOCATION '{scratch}/d'")
            conn.execute(f"USE {database}")
            conn.execute("CREATE TABLE FinWire (rectype STRING, value STRING) USING delta")
            conn.execute("INSERT INTO FinWire VALUES ('FIN', 'a12.50'), ('CMP', 'axyz')")
            conn.execute("CREATE TABLE dim (k STRING) USING delta")
            conn.execute("INSERT INTO dim VALUES ('a')")
            conn.execute("CREATE TABLE out (n DECIMAL(15, 2) NOT NULL) USING delta")
            # the fault this works around; if Sail stops failing here, the rewrite can go
            with self.assertRaisesRegex(Exception, "Cannot cast string"):
                conn.execute(self.STATEMENT)
            for statement in self.rewrite(self.STATEMENT, table_format="delta").split("; "):
                conn.execute(statement)
            self.assertEqual([str(row[0]) for row in conn.execute("SELECT n FROM out")], ["12.50"])
            self.assertEqual(
                sorted(row[1].lower() for row in conn.execute("SHOW TABLES")),
                ["dim", "finwire", "out"],
            )
        self.assertNotIn("SPARK_CONNECT_MODE_ENABLED", os.environ)

    def test_refuses_a_statement_that_already_reads_the_stored_name(self):
        with self.assertRaisesRegex(ValueError, "__bb_filtered_finwire"):
            self.rewrite(
                "INSERT INTO t SELECT CAST(v AS INT) FROM FinWire WHERE v IN "
                "(SELECT v FROM __bb_filtered_finwire) AND rectype = 'FIN'"
            )

    def test_returns_the_same_rows_on_duckdb(self):
        try:
            import duckdb
        except ImportError:
            self.skipTest("duckdb is not installed")

        def rows(statements):
            connection = duckdb.connect()
            connection.execute("CREATE TABLE FinWire (rectype TEXT, value TEXT)")
            connection.execute(
                "INSERT INTO FinWire VALUES ('FIN', 'a12.50'), ('CMP', 'axyz'), ('FIN', 'b3')"
            )
            connection.execute("CREATE TABLE dim (k TEXT)")
            connection.execute("INSERT INTO dim VALUES ('a'), ('b')")
            connection.execute("CREATE TABLE out (n DECIMAL(15, 2) NOT NULL)")
            for statement in statements:
                connection.execute(parse_one(statement, read="spark").sql("duckdb"))
            return connection.execute("SELECT n FROM out ORDER BY n").fetchall()

        self.assertEqual(rows(self.rewrite(self.STATEMENT).split("; ")), rows([self.STATEMENT]))

    def test_refuses_two_filters_that_would_share_a_stored_name(self):
        with self.assertRaisesRegex(ValueError, "__bb_filtered_finwire_2"):
            self.rewrite(
                "INSERT INTO t WITH a AS (SELECT CAST(v AS INT) AS x FROM finwire WHERE k = 1), "
                "b AS (SELECT CAST(v AS INT) AS x FROM finwire WHERE k = 2), "
                "c AS (SELECT CAST(v AS INT) AS x FROM finwire_2 WHERE k = 3) SELECT x FROM a",
                tables=["finwire", "finwire_2"],
            )


class TestRebuildKeepingDefinition(unittest.TestCase):
    UPDATE = "UPDATE t SET v = NULLIF(v, 'b') WHERE id = 2"
    COLUMNS = {"t": ["id", "v"]}

    def rewritten(self, sql=UPDATE):
        rebuilt = update_to_rebuild(parse_one(sql, read="duckdb"), columns=self.COLUMNS)
        return rebuild_table_keeping_definition(rebuilt).sql("clickhouse").split("; ")

    def test_an_update_keeps_the_table_definition(self):
        drop, create, insert, exchange, cleanup = self.rewritten()
        self.assertEqual(drop, "DROP TABLE IF EXISTS t__rebuilt")
        self.assertEqual(create, "CREATE TABLE t__rebuilt AS t")
        self.assertTrue(insert.startswith("INSERT INTO t__rebuilt SELECT "), insert)
        self.assertTrue(insert.endswith(" SETTINGS insert_null_as_default = 0"), insert)
        self.assertEqual(exchange, "EXCHANGE TABLES t AND t__rebuilt")
        self.assertEqual(cleanup, "DROP TABLE t__rebuilt")

    def test_a_with_before_the_create_moves_into_the_query(self):
        insert = self.rewritten_create(
            "WITH c AS (SELECT * FROM t) CREATE OR REPLACE TABLE t AS SELECT * FROM c"
        )[2]
        self.assertTrue(
            insert.startswith("INSERT INTO t__rebuilt WITH c AS (SELECT * FROM t) SELECT"), insert
        )
        insert = self.rewritten_create(
            "WITH RECURSIVE a AS (SELECT * FROM t) CREATE OR REPLACE TABLE t AS "
            "WITH b AS (SELECT * FROM a) SELECT * FROM b"
        )[2]
        self.assertIn("WITH RECURSIVE a AS", insert)
        self.assertIn(", b AS (SELECT * FROM a)", insert)
        with self.assertRaisesRegex(ValueError, "both WITH clauses: a"):
            self.rewritten_create(
                "WITH a AS (SELECT * FROM t) CREATE OR REPLACE TABLE t AS "
                "WITH a AS (SELECT * FROM t) SELECT * FROM a"
            )

    @staticmethod
    def ordered(sql):
        """A hand-written rebuild, marked as returning the table's columns in order."""
        tree = parse_one(sql, read="duckdb")
        tree.meta[TABLE_COLUMN_ORDER] = True
        return tree

    def rewritten_create(self, sql):
        tree = self.ordered(sql)
        return rebuild_table_keeping_definition(tree).sql("clickhouse").split("; ")

    def test_a_self_read_of_unknown_column_order_is_refused(self):
        for sql in (
            "CREATE OR REPLACE TABLE t AS SELECT b, a FROM t",
            "CREATE OR REPLACE TABLE t AS SELECT t.a, t.b FROM t",
            "WITH c AS (SELECT * FROM t) CREATE OR REPLACE TABLE t AS SELECT * FROM c",
        ):
            with self.subTest(sql):
                tree = parse_one(sql, read="duckdb")
                before = tree.sql("duckdb")
                with self.assertRaisesRegex(ValueError, "column order is unknown"):
                    rebuild_table_keeping_definition(tree, copy=False)
                self.assertEqual(tree.sql("duckdb"), before)

    def test_the_mark_survives_a_copying_rewrite_in_between(self):
        rebuilt = update_to_rebuild(parse_one(self.UPDATE, read="duckdb"), columns=self.COLUMNS)
        renamed = lowercase_identifiers(rebuilt, patterns=[r"^.*$"])
        self.assertIsNot(renamed, rebuilt)
        statements = rebuild_table_keeping_definition(renamed).sql("clickhouse")
        self.assertIn("EXCHANGE TABLES t AND t__rebuilt", statements)

    def test_sql_clickhouse_cannot_express_is_an_error(self):
        with self.assertRaisesRegex(UnsupportedError, "FOR UPDATE"):
            self.rewritten_create("CREATE OR REPLACE TABLE t AS SELECT * FROM t FOR UPDATE")

    def test_the_insert_follows_the_table_column_order(self):
        rebuilt = update_to_rebuild(
            parse_one("UPDATE t SET a = 'x' WHERE b = 'y'", read="duckdb"),
            columns={"t": ["b", "id", "a"]},
        )
        self.assertEqual(rebuilt.expression.named_selects, ["b", "id", "a"])

    def test_other_statements_and_dialects_are_left_alone(self):
        for sql in (
            "CREATE OR REPLACE TABLE t AS SELECT 1 AS a",
            "CREATE OR REPLACE TABLE t AS SELECT * FROM staging.t",
            "CREATE OR REPLACE TABLE d.t AS SELECT * FROM t",
            "CREATE OR REPLACE TABLE t AS WITH t AS (SELECT * FROM u) SELECT * FROM t",
            "WITH t AS (SELECT * FROM u) CREATE OR REPLACE TABLE t AS SELECT * FROM t",
            "CREATE TABLE t AS SELECT * FROM t",
            "CREATE OR REPLACE TEMPORARY TABLE t AS SELECT * FROM t",
        ):
            with self.subTest(sql):
                tree = parse_one(sql, read="duckdb")
                self.assertIs(rebuild_table_keeping_definition(tree), tree)
        tree = parse_one("CREATE OR REPLACE TABLE t AS SELECT * FROM t", read="duckdb")
        self.assertIs(rebuild_table_keeping_definition(tree, dialect="duckdb"), tree)

    @engines.requires_engine("chdb")
    def test_a_moved_with_runs_on_chdb(self):
        from chdb import session

        chdb = session.Session()
        try:

            def rows(sql):
                return str(chdb.query(sql, "TabSeparated")).strip().splitlines()

            chdb.query("CREATE DATABASE w ENGINE = Atomic")
            chdb.query("USE w")
            chdb.query("CREATE TABLE t (id Int32) ENGINE = MergeTree ORDER BY id")
            chdb.query("INSERT INTO t VALUES (1)")
            definition = rows("SHOW CREATE TABLE t")
            for sql, expected in (
                (
                    "WITH a AS (SELECT id FROM t) CREATE OR REPLACE TABLE t AS "
                    "WITH b AS (SELECT id + 1 AS id FROM a) SELECT id FROM b",
                    ["2"],
                ),
                (
                    "WITH RECURSIVE r AS (SELECT id FROM t UNION ALL "
                    "SELECT id + 1 FROM r WHERE id < 4) "
                    "CREATE OR REPLACE TABLE t AS SELECT id FROM r",
                    ["2", "3", "4"],
                ),
            ):
                for statement in self.rewritten_create(sql):
                    chdb.query(statement)
                self.assertEqual(rows("SELECT id FROM t ORDER BY id"), expected)
                self.assertEqual(rows("SHOW CREATE TABLE t"), definition)
                self.assertEqual(rows("SHOW TABLES"), ["t"])
        finally:
            chdb.cleanup()

    @engines.requires_engine("chdb")
    def test_columns_of_one_type_keep_their_places_on_chdb(self):
        from chdb import session

        chdb = session.Session()
        try:
            chdb.query("CREATE DATABASE o ENGINE = Atomic")
            chdb.query("USE o")
            chdb.query(
                "CREATE TABLE t (b String, id Int32, a String) ENGINE = MergeTree ORDER BY id"
            )
            chdb.query("INSERT INTO t VALUES ('y', 1, 'p'), ('z', 2, 'q')")
            rebuilt = update_to_rebuild(
                parse_one("UPDATE t SET a = 'x' WHERE b = 'y'", read="duckdb"),
                columns={"t": ["b", "id", "a"]},
            )
            for statement in (
                rebuild_table_keeping_definition(rebuilt).sql("clickhouse").split("; ")
            ):
                chdb.query(statement)
            rows = str(chdb.query("SELECT b, id, a FROM t ORDER BY id", "TabSeparated"))
            self.assertEqual(rows.strip().splitlines(), ["y\t1\tx", "z\t2\tq"])
        finally:
            chdb.cleanup()

    @engines.requires_engine("chdb")
    def test_column_types_survive_on_chdb(self):
        from chdb import session

        chdb = session.Session()
        try:

            def rows(sql):
                return str(chdb.query(sql, "TabSeparated")).strip().splitlines()

            chdb.query("CREATE DATABASE d ENGINE = Atomic")
            chdb.query("USE d")
            chdb.query("CREATE TABLE t (id Int32, v String) ENGINE = MergeTree ORDER BY id")
            chdb.query("INSERT INTO t VALUES (1, 'a'), (2, 'c')")
            definition = rows("SHOW CREATE TABLE t")
            for statement in self.rewritten():
                chdb.query(statement)
            self.assertEqual(rows("SHOW CREATE TABLE t"), definition)
            self.assertEqual(rows("SELECT id, v FROM t ORDER BY id"), ["1\ta", "2\tc"])
            self.assertEqual(rows("SHOW TABLES"), ["t"])

            chdb.query("ALTER TABLE t UPDATE v = 'b' WHERE id = 2 SETTINGS mutations_sync = 1")
            with self.assertRaises(Exception):  # NULL for a column that is not Nullable
                for statement in self.rewritten():
                    chdb.query(statement)
            self.assertEqual(rows("SELECT v FROM t ORDER BY id"), ["a", "b"])
        finally:
            chdb.cleanup()


class TestPrejoinDistinctRangeLookups(unittest.TestCase):
    COLUMNS = {
        "b": {
            "id": "INT",
            "k": "VARCHAR",
            "ts": "TIMESTAMP",
            "raw": "VARCHAR",
            "tz": "TIMESTAMPTZ",
        },
        "d": {
            "sk": "INT",
            "k": "VARCHAR(15)",
            "lo": "DATE",
            "hi": "DATE",
            "n": "INT",
            "s": "VARCHAR",
        },
    }
    CTE = "WITH t AS (SELECT b.id, b.k, b.ts FROM b) "
    BOUNDS = "CAST(t.ts AS DATE) >= d.lo AND CAST(t.ts AS DATE) < d.hi"
    JOIN = "FROM t JOIN d ON d.k = t.k AND " + BOUNDS
    QUERY = CTE + "SELECT t.id, d.sk " + JOIN

    def parse_and_rewrite(self, sql, lookups=None):
        tree = parse_one(sql, read="duckdb")
        return tree, prejoin_distinct_range_lookups(tree, lookups or {"D": "T"}, self.COLUMNS)

    def assert_unchanged(self, sql, lookups=None):
        tree, rewritten = self.parse_and_rewrite(sql, lookups)
        self.assertEqual(rewritten.sql("duckdb"), tree.sql("duckdb"))

    def assert_rewritten(self, sql):
        tree, rewritten = self.parse_and_rewrite(sql)
        self.assertNotEqual(rewritten, tree)
        return rewritten.sql("snowflake", unsupported_level=ErrorLevel.RAISE)

    def test_named_dimension_is_joined_to_distinct_keys(self):
        self.assertEqual(
            self.assert_rewritten(self.QUERY),
            "WITH t AS (SELECT b.id, b.k, b.ts FROM b), __bb_lookup AS (SELECT t.__bb_k0, t.__bb_k1, d.sk "
            "FROM (SELECT DISTINCT t.k AS __bb_k0, CAST(t.ts AS DATE) AS __bb_k1 FROM t) AS t JOIN d ON "
            "d.k = t.__bb_k0 AND t.__bb_k1 >= d.lo AND t.__bb_k1 < d.hi) SELECT t.id, d.sk FROM t "
            "JOIN __bb_lookup AS d ON d.__bb_k0 = t.k AND d.__bb_k1 = CAST(t.ts AS DATE)",
        )

    def test_types_are_followed_through_star_min_and_insert(self):
        rewritten = self.assert_rewritten(
            "INSERT INTO out WITH h AS (SELECT id, MIN(ts) AS first_ts FROM b GROUP BY id), "
            "t AS (SELECT x.*, h.first_ts FROM b AS x JOIN h ON h.id = x.id) "
            "SELECT t.id, d.sk FROM t JOIN d ON d.k = t.k AND CAST(t.first_ts AS DATE) >= d.lo "
            "AND CAST(t.first_ts AS DATE) < d.hi"
        )
        self.assertIn("CAST(t.first_ts AS DATE) AS __bb_k1", rewritten)

    def test_the_caller_names_the_dimension_and_its_probe(self):
        self.assert_unchanged(self.QUERY, {"other": "t"})
        self.assert_unchanged(self.QUERY, {"d": "other"})
        once = self.parse_and_rewrite(self.QUERY)[1]
        self.assertEqual(prejoin_distinct_range_lookups(once, {"d": "t"}, self.COLUMNS), once)

    def test_probe_and_key_types_must_be_known_and_compatible(self):
        join = "SELECT t.id, d.sk FROM t JOIN d ON d.k = t.k AND CAST(t.ts AS DATE) >= d.lo AND CAST(t.ts AS DATE) < d.hi"
        for body in (
            "SELECT b.id, b.k, b.raw AS ts FROM b",
            "SELECT b.id, b.k, b.tz AS ts FROM b",
            "SELECT b.id, b.k, CAST(b.raw AS TIMESTAMP) AS ts FROM b",
            "SELECT b.id, b.id AS k, b.ts FROM b",
            "SELECT b.id, b.k, b.unlisted AS ts FROM b",
            "SELECT b.id, b.k, u.ts FROM b JOIN u ON u.id = b.id",
            "SELECT b.id, b.k, ts FROM b JOIN b AS c ON c.id = b.id",
        ):
            with self.subTest(body):
                self.assert_unchanged(f"WITH t AS ({body}) " + join)
        for condition in ("d.n = t.k", "d.k = CAST(t.ts AS DATE)", "d.unlisted = t.k"):
            with self.subTest(condition):
                self.assert_unchanged(
                    self.CTE + f"SELECT t.id FROM t JOIN d ON {condition} AND " + self.BOUNDS
                )
        self.assert_unchanged(self.QUERY.replace("d.lo", "d.s"))

    def test_other_join_shapes_are_unchanged(self):
        head = self.CTE + "SELECT t.id, d.sk FROM t JOIN d ON d.k = t.k AND "
        for sql in (
            self.CTE + "SELECT t.id, d.sk FROM t LEFT JOIN d ON d.k = t.k AND " + self.BOUNDS,
            head + "d.n = 1",
            head + "CAST(t.ts AS DATE) >= d.lo",
            head + "CAST(t.ts AS DATE) >= d.lo AND CAST(t.ts AS DATE) <= d.hi",
            head + "t.ts >= d.lo AND t.ts < d.hi",
            head + self.BOUNDS + " AND d.n = 1",
            head + "(" + self.BOUNDS + " OR t.id = 1)",
            self.CTE + "SELECT t.id, d.sk FROM t JOIN d ON " + self.BOUNDS,
            "SELECT t.id, d.sk " + self.JOIN.replace("FROM t", "FROM b AS t"),
            self.QUERY + " JOIN u USING (s)",
            self.QUERY + " NATURAL JOIN u",
            self.CTE + "SELECT COLUMNS('sk|s') " + self.JOIN,
        ):
            with self.subTest(sql):
                self.assert_unchanged(sql)

    def test_quoted_and_ambiguous_names_are_unchanged(self):
        for sql in (
            self.QUERY.replace("t.id", 't."id"'),
            'WITH "T" AS (SELECT b.id, b.k, RANDOM() AS ts FROM b), t AS (SELECT b.id, b.k, b.ts FROM b) '
            + "SELECT t.id, d.sk "
            + self.JOIN.replace("FROM t ", 'FROM "T" AS t '),
            self.CTE.replace("WITH t", "WITH d AS (SELECT b.id FROM b), t")
            + "SELECT t.id, d.sk "
            + self.JOIN,
            self.CTE + "INSERT INTO out SELECT t.id, d.sk " + self.JOIN,
        ):
            with self.subTest(sql):
                self.assert_unchanged(sql)

    def test_unknowable_dimension_columns_are_unchanged(self):
        for sql in (
            "SELECT * " + self.JOIN,
            "SELECT d.* " + self.JOIN,
            "SELECT t.id, sk " + self.JOIN,
            "SELECT t.id, d.sk " + self.JOIN + " ORDER BY id",
            "SELECT t.id, (SELECT MAX(x.v) FROM x WHERE x.k = d.sk) " + self.JOIN,
            "SELECT t.id " + self.JOIN + " WHERE EXISTS (SELECT 1 FROM x WHERE x.k = d.sk)",
        ):
            with self.subTest(sql):
                self.assert_unchanged(self.CTE + sql)

    def test_a_source_that_may_not_repeat_is_unchanged(self):
        for body in (
            "SELECT b.id, b.k, b.ts FROM b WHERE RANDOM() < 1",
            "SELECT b.id, b.k, b.ts FROM b WHERE b.ts < CURRENT_TIMESTAMP",
            "SELECT b.id, b.k, b.ts FROM b LIMIT 10",
            "SELECT b.id, b.k, b.ts FROM b QUALIFY ROW_NUMBER() OVER (PARTITION BY b.id ORDER BY b.ts) = 1",
            "SELECT b.id, b.k, b.ts FROM b WHERE MY_UDF(b.k) = 1",
            "SELECT DISTINCT ON (b.id) b.id, b.k, b.ts FROM b",
            "SELECT b.id, b.k, b.ts FROM b USING SAMPLE 10",
            "SELECT b.id, b.k, b.ts FROM b JOIN unlisted AS u ON u.id = b.id",
        ):
            with self.subTest(body):
                self.assert_unchanged(f"WITH t AS ({body}) SELECT t.id, d.sk " + self.JOIN)

    def test_a_source_whose_columns_cannot_be_proven_is_unchanged(self):
        for body in (
            "SELECT x.id, x.k, x.ts FROM b AS x(id, raw, ts, k)",
            "SELECT x.id, x.k, x.ts FROM b AS x JOIN b AS x ON x.id = x.id",
            "SELECT x.* EXCLUDE (raw) FROM b AS x",
            "SELECT x.* REPLACE (x.raw AS ts) FROM b AS x",
            "SELECT x.* RENAME (raw AS ts) FROM b AS x",
            "SELECT b.id, b.k, b.ts, seq.NEXTVAL AS n FROM b",
            "SELECT b.id, b.k, b.ts, CURRENT_USER AS n FROM b",
            "SELECT b.id, b.k, b.ts, b.unlisted FROM b",
            "SELECT b.id, b.k, b.ts FROM b WHERE b.id IN (SELECT c.id FROM b AS c WHERE c.k = b.k)",
            "SELECT b.id, b.k, b.ts FROM b UNION ALL SELECT b.id, b.k, b.ts FROM b",
        ):
            with self.subTest(body):
                self.assert_unchanged(f"WITH t AS ({body}) SELECT t.id, d.sk " + self.JOIN)
        # `b` here is the table: the later entry of that name is not visible to `t`
        self.assert_unchanged(
            "WITH t AS (SELECT b.id, b.k, b.ts FROM b), b AS (SELECT t.id FROM t) SELECT t.id, d.sk "
            + self.JOIN
        )
        self.assert_unchanged(self.CTE + "SELECT t.id, d.sk, seq.NEXTVAL " + self.JOIN)
        self.assert_unchanged(self.CTE + "SELECT t.id, d.unlisted " + self.JOIN)

    def test_without_a_candidate_nothing_is_copied_or_parsed(self):
        columns = {**self.COLUMNS, "b": {**self.COLUMNS["b"], "unused": "not a type ("}}
        for sql, lookups in (
            (self.QUERY, {}),
            (self.QUERY, {"d": "other"}),
            (self.QUERY, {"other": "t"}),
            ("SELECT 1", {"d": "t"}),
        ):
            tree = parse_one(sql, read="duckdb")
            self.assertIs(prejoin_distinct_range_lookups(tree, lookups, columns), tree)
        tree = parse_one(self.QUERY, read="duckdb")
        rewritten = prejoin_distinct_range_lookups(tree, {"d": "t"}, columns)
        self.assertIsNot(rewritten, tree)
        self.assertEqual(tree, parse_one(self.QUERY, read="duckdb"))


if __name__ == "__main__":
    unittest.main()
