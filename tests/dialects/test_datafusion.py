from sqlglot import ErrorLevel, UnsupportedError, exp, parse_one
from sqlglot.dialects.dialect import Dialect, Dialects
from sqlglot.dialects.postgres import Postgres
from tests.dialects.test_dialect import Validator


class TestDataFusion(Validator):
    dialect = "datafusion"

    def test_datafusion(self):
        self.validate_identity("SELECT CAST(x AS INT) FROM t")
        self.validate_identity("SELECT DISTINCT ON (a) a, b FROM t ORDER BY a, b")
        self.validate_identity("SELECT d_date + 5, d_date - 30 FROM t")

        self.validate_all(
            "SELECT CAST(x AS TEXT) || 'a'",
            read={
                "datafusion": "SELECT x::TEXT || 'a'",
                "postgres": "SELECT x::TEXT || 'a'",
            },
            write={
                "datafusion": "SELECT CAST(x AS TEXT) || 'a'",
                "postgres": "SELECT CAST(x AS TEXT) || 'a'",
                "duckdb": "SELECT CAST(x AS TEXT) || 'a'",
                "spark": "SELECT CAST(x AS STRING) || 'a'",
            },
        )
        self.validate_all(
            "SELECT a FROM t ORDER BY a LIMIT 5 OFFSET 2",
            write={
                "datafusion": "SELECT a FROM t ORDER BY a LIMIT 5 OFFSET 2",
                "postgres": "SELECT a FROM t ORDER BY a LIMIT 5 OFFSET 2",
                "sqlite": "SELECT a FROM t ORDER BY a NULLS LAST LIMIT 5 OFFSET 2",
            },
        )

    def datafusion_from_duckdb(self, sql):
        # Raising on "unsupported" proves nothing was silently dropped.
        return parse_one(sql, read="duckdb").sql("datafusion", unsupported_level=ErrorLevel.RAISE)

    def test_constructs_datafusion_runs_are_kept(self):
        for duckdb_sql, expected in (
            (
                "SELECT last_value(x IGNORE NULLS) OVER (PARTITION BY a ORDER BY b), "
                "first_value(x IGNORE NULLS) OVER (ORDER BY b) FROM t",
                "SELECT LAST_VALUE(x) IGNORE NULLS OVER (PARTITION BY a ORDER BY b), "
                "FIRST_VALUE(x) IGNORE NULLS OVER (ORDER BY b) FROM t",
            ),
            ("SELECT * EXCLUDE (a, b) FROM t", "SELECT * EXCLUDE (a, b) FROM t"),
            ("SELECT t.* EXCLUDE (a) FROM t", "SELECT t.* EXCLUDE (a) FROM t"),
            (
                "SELECT TRY_CAST(a AS INTEGER), try_cast(b AS DATE) FROM t",
                "SELECT TRY_CAST(a AS INT), TRY_CAST(b AS DATE) FROM t",
            ),
            (
                "CREATE TEMPORARY TABLE x AS SELECT 1 AS a",
                "CREATE TABLE x AS SELECT 1 AS a",
            ),
            (
                "CREATE OR REPLACE TEMP TABLE x AS SELECT 1 AS a",
                "CREATE OR REPLACE TABLE x AS SELECT 1 AS a",
            ),
            (
                "INSERT INTO t SELECT $batch_id, a FROM u WHERE b = $name",
                "INSERT INTO t SELECT $batch_id, a FROM u WHERE b = $name",
            ),
        ):
            with self.subTest(duckdb_sql):
                self.assertEqual(self.datafusion_from_duckdb(duckdb_sql), expected)

    def test_time_formats_are_strftime_patterns(self):
        self.assertEqual(
            self.datafusion_from_duckdb(
                "SELECT CAST(strptime(substring(l, 1, 8), '%Y%m%d') AS DATE), "
                "strptime(l, '%Y%m%d-%H%M%S'), strftime(d, '%Y-%m-%d %H:%M:%S') FROM t"
            ),
            "SELECT CAST(TO_TIMESTAMP(SUBSTRING(l FROM 1 FOR 8), '%Y%m%d') AS DATE), "
            "TO_TIMESTAMP(l, '%Y%m%d-%H%M%S'), TO_CHAR(d, '%Y-%m-%d %H:%M:%S') FROM t",
        )
        # read back: DataFusion's own formats are not translated as PostgreSQL's are
        self.validate_identity("SELECT TO_TIMESTAMP(x, '%Y%m%d')")
        self.assertEqual(
            parse_one("SELECT TO_CHAR(d, 'YYYYMMDD')", read="postgres").sql("datafusion"),
            "SELECT TO_CHAR(d, '%Y%m%d')",
        )

    def test_regexp_extract_is_a_regexp_match_element(self):
        self.assertEqual(
            self.datafusion_from_duckdb(
                "SELECT regexp_extract(f, '[/\\\\]Batch([0-9]+)', 1), regexp_extract(f, 'a(b)'), "
                "regexp_extract(f, 'k=([a-z]+);(\\\\d)', 2) FROM t"
            ),
            "SELECT CASE WHEN f IS NULL THEN NULL ELSE COALESCE(REGEXP_MATCH(f, '[/\\\\]Batch([0-9]+)')[1], '') END, "
            "CASE WHEN f IS NULL THEN NULL ELSE COALESCE(REGEXP_MATCH(f, '(a(b))')[1], '') END, "
            "CASE WHEN f IS NULL THEN NULL ELSE COALESCE(REGEXP_MATCH(f, 'k=([a-z]+);(\\\\d)')[2], '') END FROM t",
        )

    def test_regexp_extract_with_options_is_unsupported(self):
        with self.assertRaises(UnsupportedError):
            self.datafusion_from_duckdb("SELECT regexp_extract(f, 'a(b)', 1, 'i') FROM t")
        with self.assertRaises(UnsupportedError):
            self.datafusion_from_duckdb("SELECT regexp_extract(f, p) FROM t")

    def test_arg_max_and_arg_min_are_struct_extremes(self):
        self.assertEqual(
            self.datafusion_from_duckdb("SELECT g, arg_max(a, b), arg_min(a, b) FROM t GROUP BY g"),
            "SELECT g, "
            "GET_FIELD(MAX(CASE WHEN NOT b IS NULL AND NOT a IS NULL THEN NAMED_STRUCT('k', b, 'v', a) END), 'v'), "
            "GET_FIELD(MIN(CASE WHEN NOT b IS NULL AND NOT a IS NULL THEN NAMED_STRUCT('k', b, 'v', a) END), 'v') "
            "FROM t GROUP BY g",
        )

    def test_arg_max_keeps_its_window_and_filter(self):
        self.assertEqual(
            self.datafusion_from_duckdb(
                "SELECT arg_max(a, b) OVER (PARTITION BY k ORDER BY d RANGE BETWEEN 7 PRECEDING AND "
                "CURRENT ROW), arg_min(a, b) FILTER (WHERE c > 1) FROM t"
            ),
            "SELECT GET_FIELD(MAX(CASE WHEN NOT b IS NULL AND NOT a IS NULL THEN NAMED_STRUCT('k', b, 'v', a) END) "
            "OVER (PARTITION BY k ORDER BY d RANGE BETWEEN 7 PRECEDING AND CURRENT ROW), 'v'), "
            "GET_FIELD(MIN(CASE WHEN NOT b IS NULL AND NOT a IS NULL THEN NAMED_STRUCT('k', b, 'v', a) END) "
            "FILTER(WHERE c > 1), 'v') FROM t",
        )
        self.assertEqual(
            self.datafusion_from_duckdb("SELECT arg_max(a, b) FROM t"),
            "SELECT GET_FIELD(MAX(CASE WHEN NOT b IS NULL AND NOT a IS NULL THEN NAMED_STRUCT('k', b, 'v', a) END), 'v') FROM t",
        )

    def test_named_struct_keeps_its_field_names(self):
        for read, source in (
            ("duckdb", "SELECT STRUCT(c_name AS name, c_acctbal AS balance) AS info"),
            ("netezza", "SELECT STRUCT(c_name AS name, c_acctbal AS balance) AS info"),
            ("duckdb", "SELECT {'name': c_name, 'balance': c_acctbal} AS info"),
        ):
            with self.subTest(read=read, source=source):
                self.assertEqual(
                    parse_one(source, read=read).sql("datafusion"),
                    "SELECT NAMED_STRUCT('name', c_name, 'balance', c_acctbal) AS info",
                )
        self.assertEqual(
            parse_one("SELECT STRUCT(a AS x, b)", read="duckdb").sql("datafusion"),
            "SELECT NAMED_STRUCT('x', a, 'c1', b)",
        )
        self.assertEqual(
            parse_one("SELECT STRUCT(a, b)", read="duckdb").sql("datafusion"), "SELECT ROW(a, b)"
        )

    def test_arg_max_with_a_count_is_unsupported(self):
        with self.assertRaises(UnsupportedError):
            self.datafusion_from_duckdb("SELECT arg_max(a, b, 3) FROM t")

    def test_dialect_is_registered(self):
        dialect = Dialect.get_or_raise("datafusion")
        self.assertEqual(type(dialect).__name__, "DataFusion")
        self.assertEqual(Dialects.DATAFUSION.value, "datafusion")
        self.assertIsInstance(dialect, Postgres)
        self.assertIs(Dialect.get_or_raise(Dialects.DATAFUSION).__class__, type(dialect))
        self.assertIsInstance(parse_one("x::INT", read="datafusion"), exp.Cast)
