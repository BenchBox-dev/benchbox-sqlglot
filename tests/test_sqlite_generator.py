import sqlite3
import unittest
from contextlib import closing

from sqlglot import ErrorLevel, UnsupportedError, parse_one
from sqlglot.generator import logger as generator_logger
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify
from tests import engines
from tests.dialects.test_dialect import Validator
from tests.engines import requires_engine


class TestSQLiteGenerator(Validator):
    """The fork's SQLite generator behavior (`sqlglot/generators/sqlite_benchbox.py`).

    The fork's SQLite tests live here, apart from `tests/dialects/test_sqlite.py`, so a refresh
    merges upstream's tests without them. The few upstream expectations whose text the fork
    changes stay a carried patch on that file.
    """

    dialect = "sqlite"

    def test_the_hook_makes_every_importer_use_the_fork_generator(self):
        import sqlglot
        from sqlglot.dialects.dialect import Dialect, Dialects
        from sqlglot.dialects.sqlite import SQLite
        from sqlglot.generators import sqlite, sqlite_benchbox

        fork = sqlite_benchbox.SQLiteGenerator
        self.assertIs(sqlite.SQLiteGenerator, fork)
        self.assertIs(SQLite.Generator, fork)
        self.assertIsNot(fork.__mro__[1], fork)
        self.assertEqual(fork.__mro__[1].__module__, "sqlglot.generators.sqlite")
        self.assertIs(Dialect.get_or_raise("sqlite").generator_class, fork)
        # The fork's overrides, not upstream's, write this: exact division and a padded date.
        self.assertEqual(
            sqlglot.transpile(
                "SELECT a / b, CAST('1999-5-1' AS DATE) FROM t", read="postgres", write="sqlite"
            ),
            ["SELECT CAST(a AS REAL) / b, DATE('1999-05-01') FROM t"],
        )
        # A generator module is not a dialect.
        self.assertNotIn("sqlite_benchbox", Dialect.classes)
        self.assertNotIn("SQLITE_BENCHBOX", Dialects.__members__)

    def test_month_offset_overflow_guard_before_sqlite_3_46(self):
        old = "sqlite, version=3.45"
        current = "sqlite, version=3.46"
        unversioned = "sqlite"

        def generate(sql, dialect, read="postgres", level=ErrorLevel.RAISE):
            return parse_one(sql, read=read).sql(dialect, unsupported_level=level)

        for sql, plain, floored in (
            (
                "SELECT DATE '1994-01-01' + INTERVAL '3 month'",
                "SELECT DATE(DATE('1994-01-01'), '3 MONTH')",
                "SELECT DATE(DATE('1994-01-01'), '3 MONTH', 'floor')",
            ),
            (
                "SELECT DATE '1994-01-28' - INTERVAL '1 year'",
                "SELECT DATE(DATE('1994-01-28'), '-1 YEAR')",
                "SELECT DATE(DATE('1994-01-28'), '-1 YEAR', 'floor')",
            ),
            (
                "SELECT CAST('1994-01-01' AS DATE) + INTERVAL '1 month'",
                "SELECT DATE(DATE('1994-01-01'), '1 MONTH')",
                "SELECT DATE(DATE('1994-01-01'), '1 MONTH', 'floor')",
            ),
            (
                "SELECT DATE '1994-01-15' + INTERVAL '1 year'",
                "SELECT DATE(DATE('1994-01-15'), '1 YEAR')",
                "SELECT DATE(DATE('1994-01-15'), '1 YEAR', 'floor')",
            ),
        ):
            with self.subTest(sql=sql):
                self.assertEqual(generate(sql, old), plain)
                self.assertEqual(generate(sql, current), floored)
                self.assertEqual(generate(sql, unversioned), floored)

        for read, sql, plain in (
            (
                "mysql",
                "SELECT DATE_ADD(DATE '1994-01-01', INTERVAL 1 QUARTER)",
                "SELECT DATE(DATE('1994-01-01'), ('1' * 3) || ' MONTH')",
            ),
            (
                "mysql",
                "SELECT DATE_SUB(DATE '1994-12-28', INTERVAL 1 YEAR)",
                "SELECT DATE(DATE('1994-12-28'), '-1 YEAR')",
            ),
        ):
            with self.subTest(sql=sql):
                self.assertEqual(generate(sql, old, read), plain)

        for read, sql in (
            ("postgres", "SELECT DATE '1994-01-31' + INTERVAL '1 month'"),
            ("postgres", "SELECT DATE '1994-01-29' + INTERVAL '1 year'"),
            ("postgres", "SELECT DATE '1996-02-29' + INTERVAL '1 year'"),
            ("postgres", "SELECT CAST('1994-01-31' AS DATE) + INTERVAL '1 month'"),
            ("mysql", "SELECT DATE_ADD(DATE '1994-01-31', INTERVAL 1 QUARTER)"),
            ("mysql", "SELECT d - INTERVAL 1 MONTH FROM t"),
            ("mysql", "SELECT CURRENT_DATE + INTERVAL 1 YEAR"),
            ("postgres", "SELECT CAST('not a date' AS DATE) + INTERVAL '1 month'"),
            ("postgres", "SELECT CAST('1994-02-30' AS DATE) + INTERVAL '1 month'"),
            ("postgres", "SELECT CAST(x AS DATE) + INTERVAL '1 month' FROM t"),
        ):
            with self.subTest(sql=sql):
                with self.assertRaisesRegex(UnsupportedError, "requires SQLite 3.46"):
                    generate(sql, old, read)
                self.assertIn("'floor'", generate(sql, current, read, ErrorLevel.IGNORE))

        self.assertEqual(
            generate("SELECT DATE '1994-01-31' + INTERVAL '1 day'", old),
            "SELECT DATE(DATE('1994-01-31'), '1 DAY')",
        )

    def test_month_offset_of_a_safe_literal_executes_on_any_sqlite(self):
        dialect = "sqlite, version=3.45"
        with closing(sqlite3.connect(":memory:")) as connection:
            for sql, expected in (
                ("SELECT DATE '1994-01-01' + INTERVAL '3 month'", "1994-04-01"),
                ("SELECT DATE '1994-01-28' + INTERVAL '1 month'", "1994-02-28"),
                ("SELECT DATE '1996-02-28' + INTERVAL '1 year'", "1997-02-28"),
                ("SELECT DATE '1994-03-15' - INTERVAL '1 year'", "1993-03-15"),
            ):
                with self.subTest(sql=sql):
                    generated = parse_one(sql, read="postgres").sql(
                        dialect, unsupported_level=ErrorLevel.RAISE
                    )
                    self.assertEqual(connection.execute(generated).fetchone(), (expected,))

    def test_interval_arithmetic_unknown_type_warning_text(self):
        # BenchBox refuses a SQLite translation that reports this exact sentence, because the
        # DATE() it writes drops the time of an untyped TIMESTAMP column. Rewording it would
        # silently disable that guard.
        with self.assertLogs(generator_logger, level="WARNING") as logs:
            self.assertEqual(
                parse_one("SELECT ts + INTERVAL '1' DAY FROM t", read="postgres").sql("sqlite"),
                "SELECT DATE(ts, '1 DAY') FROM t",
            )
        self.assertIn("SQLite DATE() may discard the time in interval arithmetic.", logs.output[0])

    @requires_engine("sqlite")
    @requires_engine("duckdb")
    def test_typed_timestamp_plus_interval_keeps_the_time(self):
        # A TIMESTAMP known from a CAST, or from qualify plus annotate_types with a schema, is
        # written with DATETIME() and returns DuckDB's rows. annotate_types alone does not type
        # an unqualified column, so that path still writes DATE() and warns (test above).
        setup = (
            "CREATE TABLE t (ts TIMESTAMP)",
            "INSERT INTO t VALUES ('2024-01-01 06:00:00'), ('2024-01-01 18:00:00')",
        )
        query = "SELECT COUNT(*) FROM t WHERE {ts} + INTERVAL '1' DAY >= TIMESTAMP '2024-01-02 12:00:00'"
        schema = {"t": {"ts": "TIMESTAMP"}}
        for label, sql in (
            ("cast", query.format(ts="CAST(ts AS TIMESTAMP)")),
            ("schema", query.format(ts="ts")),
        ):
            with self.subTest(typed_by=label):
                expression = parse_one(sql, read="postgres")
                if label == "schema":
                    expression = annotate_types(
                        qualify(expression, schema=schema, dialect="postgres"),
                        schema=schema,
                        dialect="postgres",
                    )
                translated = expression.sql("sqlite", unsupported_level=ErrorLevel.RAISE)
                self.assertIn("DATETIME(", translated)
                results = {}
                for engine, text in (
                    ("sqlite", translated),
                    ("duckdb", parse_one(sql, read="postgres").sql("duckdb")),
                ):
                    with engines.connect(engine) as connection:
                        for statement in setup:
                            connection.execute(statement)
                        results[engine] = connection.execute(text)
                self.assertEqual(results["duckdb"], [(1,)])
                self.assertEqual(results["sqlite"], results["duckdb"])

    def test_current_date_subday_intervals_preserve_time(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            for read in ("postgres", "duckdb"):
                for interval, modifier in (
                    ("+ INTERVAL '1 hour'", "+1 hour"),
                    ("- INTERVAL '1 minute'", "-1 minute"),
                    ("+ INTERVAL '1 second'", "+1 second"),
                ):
                    with self.subTest(read=read, interval=interval):
                        sql = parse_one(
                            f"SELECT CURRENT_DATE {interval} AS shifted", read=read
                        ).sql("sqlite", unsupported_level=ErrorLevel.RAISE)
                        [(actual, expected)] = connection.execute(
                            f"SELECT shifted, DATETIME(CURRENT_DATE, ?) FROM ({sql})", (modifier,)
                        ).fetchall()
                        self.assertIsNotNone(expected)
                        self.assertEqual(actual, expected)

    def test_current_date_date_add_returns_date_without_warning(self):
        sql = parse_one(
            "SELECT DATE_ADD(CURRENT_DATE(), INTERVAL 1 DAY) AS shifted", read="bigquery"
        ).sql("sqlite", unsupported_level=ErrorLevel.RAISE)
        with closing(sqlite3.connect(":memory:")) as connection:
            self.assertEqual(
                connection.execute(
                    f"SELECT shifted = DATE(CURRENT_DATE, '+1 day') FROM ({sql})"
                ).fetchall(),
                [(1,)],
            )

    def test_date_plus_interval_stays_a_date(self):
        # A DATE plus a day-or-larger interval stays a DATE even where the source dialect types
        # the sum as a TIMESTAMP, so it compares correctly with date text (TPC-DS Q21 and Q40).
        self.validate_all(
            "SELECT DATE(DATE('2024-01-31'), '30 DAYS'), DATE(DATE('2024-01-15'), '1 MONTH', 'floor')",
            read={
                "postgres": "SELECT DATE '2024-01-31' + INTERVAL '30 days', "
                "DATE '2024-01-15' + INTERVAL '1 month'"
            },
        )
        for sql, expected in (
            (
                "SELECT DATE '2024-01-31' - INTERVAL '30 days'",
                "SELECT DATE(DATE('2024-01-31'), '-30 DAYS')",
            ),
            (
                "SELECT DATE '2024-01-31' + INTERVAL '1 month'",
                "SELECT DATE(DATE('2024-01-31'), '1 MONTH', 'floor')",
            ),
        ):
            with self.subTest(sql=sql):
                annotated = annotate_types(parse_one(sql, read="postgres"), dialect="postgres")
                self.assertEqual(annotated.sql("sqlite"), expected)
        for sql in (
            "SELECT CURRENT_DATE - INTERVAL 90 DAY",
            "SELECT DATE_SUB(CURRENT_DATE, INTERVAL 90 DAY)",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(
                    parse_one(sql, read="mysql").sql("sqlite", unsupported_level=ErrorLevel.RAISE),
                    "SELECT DATE(CURRENT_DATE, '-90 DAY')",
                )

    def test_date_plus_interval_stays_a_date_execution(self):
        cases = [
            ("SELECT DATE '2024-01-31' + INTERVAL '30 days'", "2024-03-01"),
            (
                "SELECT TIMESTAMP '2024-01-15 23:30:00' + INTERVAL '1 day'",
                "2024-01-16 23:30:00",
            ),
            (
                "SELECT d - INTERVAL '2 hours' FROM (SELECT '2024-01-15' AS d)",
                "2024-01-14 22:00:00",
            ),
        ]
        if sqlite3.sqlite_version_info >= (3, 46):
            cases += [
                ("SELECT DATE '2024-01-15' + INTERVAL '1 month'", "2024-02-15"),
                ("SELECT DATE '2024-02-28' + INTERVAL '1 year'", "2025-02-28"),
            ]
        with closing(sqlite3.connect(":memory:")) as connection:
            for sql, expected in cases:
                with self.subTest(sql=sql):
                    generated = parse_one(sql, read="postgres").sql(
                        "sqlite", unsupported_level=ErrorLevel.RAISE
                    )
                    self.assertEqual([(expected,)], connection.execute(generated).fetchall())

    def test_date_extraction(self):
        for part, fmt in (("YEAR", "%Y"), ("MONTH", "%m"), ("DAY", "%d")):
            self.validate_all(
                f"SELECT CAST(STRFTIME('{fmt}', DATE('2020-06-01')) AS INTEGER)",
                read={
                    dialect: f"SELECT EXTRACT({part} FROM DATE '2020-06-01')"
                    for dialect in ("postgres", "duckdb")
                },
            )
        self.validate_all(
            "SELECT CAST(CAST(STRFTIME('%Y', DATE('2020-06-01')) AS INTEGER) AS REAL) / 3 > 673",
            read={
                dialect: "SELECT EXTRACT(YEAR FROM DATE '2020-06-01') / 3 > 673"
                for dialect in ("postgres", "duckdb")
            },
        )
        for source in (
            "EXTRACT(YEAR FROM TIMESTAMP '2020-06-01 12:00:00')",
            "EXTRACT(HOUR FROM DATE '2020-06-01')",
            "EXTRACT(YEAR FROM INTERVAL '1' YEAR)",
            "EXTRACT(EPOCH FROM d)",
            "DATE_PART('year', DATE '2020-06-01')",
        ):
            with self.subTest(source=source), self.assertRaises(UnsupportedError):
                parse_one(source, read="postgres").sql("sqlite", unsupported_level=ErrorLevel.RAISE)

    def test_date_extraction_execution(self):
        connection = sqlite3.connect(":memory:")
        try:
            for dialect in ("postgres", "duckdb"):
                for value in ("2000-02-29", "1900-03-01", "2024-12-31", None):
                    source_value = "NULL" if value is None else f"'{value}'"
                    fields = tuple(map(int, value.split("-"))) if value else (None, None, None)
                    query = "SELECT " + ", ".join(
                        f"EXTRACT({part} FROM CAST({source_value} AS DATE))"
                        for part in ("YEAR", "MONTH", "DAY")
                    )
                    sql = parse_one(query, read=dialect).sql("sqlite")
                    self.assertEqual(connection.execute(sql).fetchone(), fields)

                for query, expected in (
                    ("SELECT 2020 / 3 > 673", (0 if dialect == "postgres" else 1,)),
                    (
                        "SELECT CAST(2020 AS INTEGER) / 3 > 673",
                        (0 if dialect == "postgres" else 1,),
                    ),
                    ("SELECT -EXTRACT(YEAR FROM DATE '2020-06-01') / 3 < -673", (1,)),
                    ("SELECT EXTRACT(YEAR FROM CAST(NULL AS DATE)) / 3 IS NULL", (1,)),
                    (
                        "WITH dates(d) AS (VALUES ('2020-06-01')) "
                        "SELECT EXTRACT(YEAR FROM CAST(d AS DATE)) / 3 > 673 FROM dates",
                        (1,),
                    ),
                    (
                        "WITH t AS (SELECT EXTRACT(YEAR FROM DATE '2020-06-01') AS y) "
                        "SELECT CAST(y AS TEXT), y / 3 > 673, COALESCE(y, 0) / 3 > 673 FROM t",
                        ("2020", 1, 1),
                    ),
                    (
                        "SELECT EXTRACT(YEAR FROM COALESCE(CAST(NULL AS DATE), DATE '2020-06-01'))",
                        (2020,),
                    ),
                    (
                        "SELECT CAST(EXTRACT(YEAR FROM DATE '2020-06-01') AS INTEGER) / 3 > 673",
                        (0 if dialect == "postgres" else 1,),
                    ),
                    (
                        "SELECT (EXTRACT(YEAR FROM DATE '2020-06-01') / 3) / 2 > 336.5",
                        (1,),
                    ),
                ):
                    with self.subTest(dialect=dialect, query=query):
                        sql = parse_one(query, read=dialect).sql("sqlite")
                        self.assertEqual(connection.execute(sql).fetchone(), expected)
        finally:
            connection.close()

    def test_integer_division_dividend_is_real(self):
        # SQLite divides two INTEGER values with truncation. A source `/` that may truncate
        # (typed: PostgreSQL, Netezza, MySQL...) is written as an exact quotient unless an
        # operand is already REAL or both operands are integer by syntax (integer literals,
        # integer CASTs), which keep the source's truncating division.
        for source in ("netezza", "postgres", "mysql", "duckdb"):
            with self.subTest(source=source):
                self.validate_all(
                    "SELECT CAST(a AS REAL) / b, CAST(SUM(a) AS REAL) / SUM(b), "
                    "CAST((a + 1) AS REAL) / 2, CAST(COUNT(*) AS REAL) / COUNT(b)",
                    read={
                        source: "SELECT a / b, SUM(a) / SUM(b), (a + 1) / 2, COUNT(*) / COUNT(b)"
                    },
                )
        for source in ("netezza", "postgres"):
            with self.subTest(source=source):
                self.validate_all(
                    "SELECT 2020 / 3, (1000 - 64) / 10, 7 / 2 / 2",
                    read={source: "SELECT 2020 / 3, (1000 - 64) / 10, 7 / 2 / 2"},
                )
        self.validate_all(
            "SELECT CAST(2020 AS REAL) / 3, CAST((1000 - 64) AS REAL) / 10",
            read={"duckdb": "SELECT 2020 / 3, (1000 - 64) / 10"},
        )
        for source in ("netezza", "postgres"):
            with self.subTest(source=source):
                self.validate_all(
                    "SELECT a / 2.0, 100.00 * a / b, (CAST(a AS REAL) / b) / c, "
                    "CAST(a AS REAL) / b / c, a / CAST(b AS REAL), AVG(a) / b, "
                    "CAST(a AS INTEGER) / 3, CAST(a AS INTEGER) / CAST(b AS INTEGER), "
                    "(CAST(a AS INTEGER) + 1) / 2",
                    read={
                        source: "SELECT a / 2.0, 100.00 * a / b, (a / b) / c, a / b / c, "
                        "a / CAST(b AS DOUBLE PRECISION), AVG(a) / b, CAST(a AS INT) / 3, "
                        "CAST(a AS INT) / CAST(b AS INT), (CAST(a AS INT) + 1) / 2"
                    },
                )

    @requires_engine("sqlite")
    @requires_engine("duckdb")
    def test_integer_division_ratio_execution(self):
        # TPC-DS Q21 shape: a ratio of two integer SUMs inside BETWEEN 2.0/3.0 AND 3.0/2.0.
        # DuckDB divides exactly and is the oracle for the rows SQLite must return.
        setup = (
            "CREATE TABLE inv (w VARCHAR, item VARCHAR, d VARCHAR, q INTEGER)",
            "INSERT INTO inv VALUES "
            "('W1', 'a', '2000-01-01', 3), ('W1', 'a', '2000-02-01', 4), "
            "('W1', 'b', '2000-01-01', 3), ('W1', 'b', '2000-02-01', 2), "
            "('W1', 'c', '2000-01-01', 2), ('W1', 'c', '2000-02-01', 2), "
            "('W1', 'd', '2000-01-01', 1), ('W1', 'd', '2000-02-01', 2), "
            "('W1', 'e', '2000-01-01', 0), ('W1', 'e', '2000-02-01', 5)",
        )
        ratio = (
            "SELECT * FROM (SELECT w, item, "
            "SUM(CASE WHEN d < '2000-01-15' THEN q ELSE 0 END) AS inv_before, "
            "SUM(CASE WHEN d >= '2000-01-15' THEN q ELSE 0 END) AS inv_after "
            "FROM inv GROUP BY w, item) AS x "
            "WHERE (CASE WHEN inv_before > 0 THEN inv_after / inv_before ELSE NULL END) "
            "BETWEEN 2.0 / 3.0 AND 3.0 / 2.0 ORDER BY w, item"
        )
        quotients = (
            "SELECT item, SUM(q) / COUNT(*), CAST(SUM(q) AS INTEGER) / 2, SUM(q) / 2.0, "
            "(1000 - 64) / 10, 7 / 2 FROM inv GROUP BY item ORDER BY item"
        )
        for source in ("netezza", "postgres", "duckdb"):
            for query in (ratio, quotients):
                with self.subTest(source=source, query=query[:40]):
                    results = {}
                    for engine, target in (("sqlite", "sqlite"), ("duckdb", "duckdb")):
                        with engines.connect(engine) as connection:
                            for statement in setup:
                                connection.execute(statement)
                            translated = parse_one(query, read=source).sql(target)
                            results[engine] = connection.execute(translated)
                    if query is ratio:
                        self.assertEqual(
                            results["duckdb"],
                            [("W1", "a", 3, 4), ("W1", "b", 3, 2), ("W1", "c", 2, 2)],
                        )
                        self.assertEqual(results["sqlite"], results["duckdb"])
                    else:
                        # Every quotient but the explicit CAST(...) one is exact on both engines.
                        for sqlite_row, duckdb_row in zip(results["sqlite"], results["duckdb"]):
                            self.assertEqual(sqlite_row[0], duckdb_row[0])
                            self.assertAlmostEqual(sqlite_row[1], duckdb_row[1])
                            self.assertAlmostEqual(sqlite_row[3], duckdb_row[3])
                            literals = (93.6, 3.5) if source == "duckdb" else (93, 3)
                            self.assertEqual(sqlite_row[4:6], literals)

    @requires_engine("sqlite")
    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 46), "Requires SQLite's floor modifier")
    def test_date_interval_month_year_execution(self):
        # Month and year offsets clamp at month end with SQLite's 'floor' modifier, so
        # they agree with calendar arithmetic; SQLite before 3.46 returns NULL for it.
        cases = (
            ("DATE '1994-01-01' + INTERVAL '1' YEAR", "1995-01-01"),
            ("DATE '1994-12-01' + INTERVAL '3' MONTH", "1995-03-01"),
            ("DATE '1996-02-28' + INTERVAL '1' YEAR", "1997-02-28"),
            ("DATE '2024-01-28' + INTERVAL '1' MONTH", "2024-02-28"),
            ("DATE '1994-01-01' - INTERVAL '1' MONTH", "1993-12-01"),
            ("DATE '1994-01-15' - INTERVAL '2' MONTH", "1993-11-15"),
            ("DATE '1994-03-10' - INTERVAL '-2' MONTH", "1994-05-10"),
            ("DATE '2024-03-01' - INTERVAL '1' YEAR", "2023-03-01"),
            ("CAST('1994-01-01' AS DATE) + INTERVAL '1' YEAR", "1995-01-01"),
            ("CAST(NULL AS DATE) + INTERVAL '1' MONTH", None),
        )
        with engines.connect("sqlite") as connection:
            for dialect in ("postgres", "duckdb"):
                for source, expected in cases:
                    with self.subTest(dialect=dialect, source=source):
                        sql = parse_one(f"SELECT {source}", read=dialect).sql(
                            "sqlite", unsupported_level=ErrorLevel.RAISE
                        )
                        rows = connection.execute(sql)
                        self.assertEqual(rows, [(expected,)])
                        self.assertIs(type(rows[0][0]), type(expected))

    @requires_engine("sqlite")
    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 46), "Requires SQLite's floor modifier")
    def test_date_interval_text_comparison_execution(self):
        with engines.connect("sqlite") as connection:
            connection.execute("CREATE TABLE items (ship_date TEXT)")
            for value in ("1993-12-31", "1994-01-01", "1994-06-15", "1994-12-31", "1995-01-01"):
                connection.execute(f"INSERT INTO items VALUES ('{value}')")
            sql = parse_one(
                "SELECT ship_date FROM items WHERE ship_date >= DATE '1994-01-01' "
                "AND ship_date < DATE '1994-01-01' + INTERVAL '1' YEAR ORDER BY 1",
                read="postgres",
            ).sql("sqlite", unsupported_level=ErrorLevel.RAISE)
            self.assertEqual(
                connection.execute(sql), [("1994-01-01",), ("1994-06-15",), ("1994-12-31",)]
            )

    def test_extract_time_parts_and_unknown_input(self):
        for part, fmt in (
            ("YEAR", "%Y"),
            ("MONTH", "%m"),
            ("DAY", "%d"),
            ("HOUR", "%H"),
            ("MINUTE", "%M"),
            ("SECOND", "%S"),
        ):
            self.validate_all(
                f"SELECT CAST(STRFTIME('{fmt}', d) AS INTEGER) FROM t",
                read={
                    dialect: f"SELECT EXTRACT({part} FROM d) FROM t"
                    for dialect in ("postgres", "duckdb", "clickhouse")
                    if part != "SECOND" or dialect != "postgres"
                },
            )
        self.validate_all(
            "SELECT CAST(CAST(STRFTIME('%Y', d) AS INTEGER) AS REAL) / 3 FROM t",
            read={"postgres": "SELECT EXTRACT(YEAR FROM d) / 3 FROM t"},
        )
        self.validate_all(
            "SELECT CAST(STRFTIME('%H', event_time) AS INTEGER), "
            "CAST(STRFTIME('%M', event_time) AS INTEGER), "
            "STRFTIME('%Y-%m-%d %H:%M:00', event_time) FROM events",
            read={
                "clickhouse": "SELECT EXTRACT(HOUR FROM event_time), "
                "EXTRACT(MINUTE FROM event_time), DATE_TRUNC('MINUTE', event_time) FROM events"
            },
        )
        for source in (
            "EXTRACT(YEAR FROM CAST(d AS TIMESTAMP))",
            "EXTRACT(SECOND FROM TIMESTAMP '2020-06-01 12:30:45.5')",
            "EXTRACT(MINUTE FROM DATE '2020-06-01')",
            "EXTRACT(WEEK FROM d)",
            "DATE_PART('hour', d)",
            "DATE_PART('second', d)",
        ):
            with self.subTest(source=source), self.assertRaises(UnsupportedError):
                parse_one(source, read="postgres").sql("sqlite", unsupported_level=ErrorLevel.RAISE)

    @requires_engine("sqlite")
    def test_extract_time_parts_and_unknown_input_execution(self):
        with engines.connect("sqlite") as connection:
            connection.execute("CREATE TABLE t (d TEXT, ts TEXT)")
            connection.execute(
                "INSERT INTO t VALUES ('2024-02-29', '2024-02-29 13:45:07'), "
                "('1999-12-31', '1999-12-31 23:59:21.250'), (NULL, NULL)"
            )
            for dialect in ("postgres", "duckdb", "redshift"):
                whole, fractional = (7.0, 21.25) if dialect == "postgres" else (7, 21)
                cases = (
                    (
                        "SELECT EXTRACT(YEAR FROM d), EXTRACT(MONTH FROM d), EXTRACT(DAY FROM d) FROM t",
                        [(2024, 2, 29), (1999, 12, 31), (None, None, None)],
                    ),
                    (
                        "SELECT EXTRACT(HOUR FROM ts), EXTRACT(MINUTE FROM ts), EXTRACT(SECOND FROM ts) FROM t",
                        [(13, 45, whole), (23, 59, fractional), (None, None, None)],
                    ),
                    (
                        "SELECT EXTRACT(YEAR FROM d) / 3 FROM t",
                        [(2024 / 3,), (1999 / 3,), (None,)],
                    ),
                )
                for source, expected in cases:
                    with self.subTest(dialect=dialect, source=source):
                        sql = parse_one(source, read=dialect).sql(
                            "sqlite", unsupported_level=ErrorLevel.RAISE
                        )
                        rows = connection.execute(sql)
                        self.assertEqual(rows, expected)
                        self.assertEqual(
                            [tuple(map(type, row)) for row in rows],
                            [tuple(map(type, row)) for row in expected],
                        )

    def test_date_trunc(self):
        for unit, fmt in (
            ("YEAR", "%Y-01-01 00:00:00"),
            ("MONTH", "%Y-%m-01 00:00:00"),
            ("DAY", "%Y-%m-%d 00:00:00"),
            ("HOUR", "%Y-%m-%d %H:00:00"),
            ("MINUTE", "%Y-%m-%d %H:%M:00"),
            ("SECOND", "%Y-%m-%d %H:%M:%S"),
        ):
            self.validate_all(
                f"SELECT STRFTIME('{fmt}', ts) FROM t",
                read={
                    dialect: f"SELECT DATE_TRUNC('{unit.lower()}', ts) FROM t"
                    for dialect in ("postgres", "duckdb", "clickhouse")
                },
            )
        self.validate_all(
            "SELECT STRFTIME('%Y-%m-%d 00:00:00', DATE('2020-03-17'))",
            read={"postgres": "SELECT DATE_TRUNC('day', DATE '2020-03-17')"},
        )
        for source in (
            "DATE_TRUNC('week', ts)",
            "DATE_TRUNC('quarter', ts)",
            "DATE_TRUNC('year', ts, 'UTC')",
            "DATE_TRUNC('day', CAST(ts AS TIMESTAMP))",
        ):
            with self.subTest(source=source), self.assertRaises(UnsupportedError):
                parse_one(source, read="postgres").sql("sqlite", unsupported_level=ErrorLevel.RAISE)

    @requires_engine("sqlite")
    def test_date_trunc_execution(self):
        with engines.connect("sqlite") as connection:
            connection.execute("CREATE TABLE t (ts TEXT)")
            connection.execute(
                "INSERT INTO t VALUES ('2024-02-29 13:45:07'), ('1999-12-31 23:59:59'), (NULL)"
            )
            expected = {
                "year": ("2024-01-01 00:00:00", "1999-01-01 00:00:00", None),
                "month": ("2024-02-01 00:00:00", "1999-12-01 00:00:00", None),
                "day": ("2024-02-29 00:00:00", "1999-12-31 00:00:00", None),
                "hour": ("2024-02-29 13:00:00", "1999-12-31 23:00:00", None),
                "minute": ("2024-02-29 13:45:00", "1999-12-31 23:59:00", None),
                "second": ("2024-02-29 13:45:07", "1999-12-31 23:59:59", None),
            }
            for dialect in ("postgres", "duckdb", "clickhouse"):
                for unit, values in expected.items():
                    source = f"SELECT DATE_TRUNC('{unit}', ts) FROM t"
                    with self.subTest(dialect=dialect, source=source):
                        sql = parse_one(source, read=dialect).sql(
                            "sqlite", unsupported_level=ErrorLevel.RAISE
                        )
                        rows = connection.execute(sql)
                        self.assertEqual(rows, [(value,) for value in values])
                        self.assertEqual(
                            [type(row[0]) for row in rows], [type(value) for value in values]
                        )

    def test_date_integer_arithmetic_counts_days(self):
        for source, expected in (
            ("CAST(d AS DATE) + 5", "DATE(DATE(d), '5 DAY')"),
            ("5 + CAST(d AS DATE)", "DATE(DATE(d), '5 DAY')"),
            ("CAST(d AS DATE) - 5", "DATE(DATE(d), '-5 DAY')"),
            (
                "CAST(d AS DATE) + (CAST(n AS INT) + 1)",
                "DATE(DATE(d), (CAST(n AS INTEGER) + 1) || ' DAY')",
            ),
            ("CAST(d AS DATE) - CAST(n AS INT)", "DATE(DATE(d), (-CAST(n AS INTEGER)) || ' DAY')"),
            (
                "CAST(d AS DATE) - CAST(e AS DATE)",
                "CAST((JULIANDAY(DATE(d)) - JULIANDAY(DATE(e))) AS INTEGER)",
            ),
        ):
            for dialect in ("postgres", "duckdb", "netezza"):
                with self.subTest(dialect=dialect, source=source):
                    sql = parse_one(f"SELECT {source} FROM t", read=dialect).sql(
                        "sqlite", unsupported_level=ErrorLevel.RAISE
                    )
                    self.assertEqual(sql, f"SELECT {expected} FROM t")

        for source in (
            "d + 5",
            "n + 5",
            "CAST(d AS DATE) + 1.5",
            "CAST(d AS DATE) + n",
            "5 - CAST(d AS DATE)",
        ):
            with self.subTest(source=source):
                sql = parse_one(f"SELECT {source} FROM t", read="postgres").sql("sqlite")
                self.assertNotIn("DAY", sql)
                self.assertNotIn("JULIANDAY", sql)

    def test_date_truncation_compares_with_a_date(self):
        for source, expected in (
            (
                "DATE_TRUNC('month', d) = CAST(e AS DATE)",
                "STRFTIME('%Y-%m-01 00:00:00', d) = DATETIME(DATE(e))",
            ),
            (
                "CAST(e AS DATE) <> DATE_TRUNC('month', d)",
                "DATETIME(DATE(e)) <> STRFTIME('%Y-%m-01 00:00:00', d)",
            ),
            (
                "DATE_TRUNC('year', d) BETWEEN CAST(e AS DATE) AND CAST(f AS DATE)",
                "STRFTIME('%Y-01-01 00:00:00', d) BETWEEN DATETIME(DATE(e)) AND DATETIME(DATE(f))",
            ),
            (
                "CAST(e AS DATE) BETWEEN DATE_TRUNC('year', d) AND DATE_TRUNC('year', f)",
                "DATETIME(DATE(e)) BETWEEN STRFTIME('%Y-01-01 00:00:00', d) "
                "AND STRFTIME('%Y-01-01 00:00:00', f)",
            ),
            (
                "DATE_TRUNC('day', d) >= CAST(e AS DATE) AND DATE_TRUNC('day', d) < CAST(f AS DATE)",
                "STRFTIME('%Y-%m-%d 00:00:00', d) >= DATETIME(DATE(e)) "
                "AND STRFTIME('%Y-%m-%d 00:00:00', d) < DATETIME(DATE(f))",
            ),
            (
                "DATE_TRUNC('day', d) <= CAST(e AS DATE) OR DATE_TRUNC('day', d) > CAST(f AS DATE)",
                "STRFTIME('%Y-%m-%d 00:00:00', d) <= DATETIME(DATE(e)) "
                "OR STRFTIME('%Y-%m-%d 00:00:00', d) > DATETIME(DATE(f))",
            ),
            ("DATE_TRUNC('month', d) = e", "STRFTIME('%Y-%m-01 00:00:00', d) = e"),
            ("CAST(e AS DATE) = f", "DATE(e) = f"),
        ):
            for dialect in ("postgres", "duckdb"):
                with self.subTest(dialect=dialect, source=source):
                    sql = parse_one(f"SELECT 1 FROM t WHERE {source}", read=dialect).sql(
                        "sqlite", unsupported_level=ErrorLevel.RAISE
                    )
                    self.assertEqual(sql, f"SELECT 1 FROM t WHERE {expected}")

    def test_marked_date_columns_are_dates(self):
        from sqlglot.benchbox.rewrites import mark_date_columns

        for source, expected in (
            ("d_date + 5", "DATE(d_date, '5 DAY')"),
            ("d1.d_date - 30", "DATE(d1.d_date, '-30 DAY')"),
            (
                "d1.d_date - d2.d_date",
                "CAST((JULIANDAY(d1.d_date) - JULIANDAY(d2.d_date)) AS INTEGER)",
            ),
            ("d_date_sk + 5", "d_date_sk + 5"),
        ):
            for dialect in ("netezza", "postgres", "duckdb"):
                with self.subTest(dialect=dialect, source=source):
                    tree = mark_date_columns(
                        parse_one(f"SELECT {source} FROM t", read=dialect), ["d_date"]
                    )
                    self.assertEqual(
                        tree.sql("sqlite", unsupported_level=ErrorLevel.RAISE),
                        f"SELECT {expected} FROM t",
                    )

    @requires_engine("sqlite")
    @requires_engine("duckdb")
    def test_date_semantics_match_duckdb_execution(self):
        from sqlglot.benchbox.rewrites import mark_date_columns

        rows = (
            ("2000-01-01", "2000-01-06", "2000-01-01"),
            ("2000-01-10", "2000-01-10", "2000-03-01"),
            ("2000-02-29", "2000-03-05", "2000-02-01"),
            ("1999-12-31", "2000-01-01", "2000-01-01"),
            (None, "2000-01-01", None),
        )
        queries = (
            "SELECT d1 + 5, d1 - 5, d2 - d1 FROM t ORDER BY d1, d2",
            "SELECT d1 FROM t WHERE d2 > d1 + 5 ORDER BY d1",
            "SELECT d1 FROM t WHERE d2 BETWEEN d1 - 1 AND d1 + 5 ORDER BY d1",
            "SELECT d1 FROM t WHERE DATE_TRUNC('month', d1) = d3 ORDER BY d1",
            "SELECT d1 FROM t WHERE DATE_TRUNC('month', d1) <> d3 ORDER BY d1",
            "SELECT d1 FROM t WHERE DATE_TRUNC('month', d1) >= d3 ORDER BY d1",
            "SELECT d1 FROM t WHERE DATE_TRUNC('month', d1) BETWEEN d3 AND d2 ORDER BY d1",
            "SELECT d1 FROM t WHERE d3 < DATE_TRUNC('year', d1) ORDER BY d1",
        )
        for dialect in ("postgres", "duckdb"):
            for query in queries:
                outputs = {}
                for engine in ("sqlite", "duckdb"):
                    with engines.connect(engine) as connection:
                        column = "TEXT" if engine == "sqlite" else "DATE"
                        connection.execute(
                            f"CREATE TABLE t (d1 {column}, d2 {column}, d3 {column})"
                        )
                        for row in rows:
                            values = ", ".join("NULL" if v is None else f"'{v}'" for v in row)
                            connection.execute(f"INSERT INTO t VALUES ({values})")
                        tree = mark_date_columns(parse_one(query, read=dialect), ["d1", "d2", "d3"])
                        sql = tree.sql(engine, unsupported_level=ErrorLevel.RAISE)
                        outputs[engine] = [
                            tuple(None if v is None else str(v) for v in row)
                            for row in connection.execute(sql)
                        ]
                with self.subTest(dialect=dialect, query=query):
                    self.assertEqual(outputs["sqlite"], outputs["duckdb"])

    def test_unpadded_date_literals_are_written_zero_padded(self):
        for source, expected in (
            ("CAST('1999-5-01' AS DATE)", "DATE('1999-05-01')"),
            ("DATE '1999-5-1'", "DATE('1999-05-01')"),
            ("CAST('99-12-3' AS DATE)", "DATE('0099-12-03')"),
            ("CAST('1999-05-01' AS DATE)", "DATE('1999-05-01')"),
            ("CAST(' 1999-5-1 ' AS DATE)", "DATE('1999-05-01')"),
            ("CAST('1999-5-01' AS DATE) + INTERVAL '60' DAY", "DATE(DATE('1999-05-01'), '60 DAY')"),
            (
                "CAST('1999-5-01' AS DATE) - INTERVAL '2' MONTH",
                "DATE(DATE('1999-05-01'), '-2 MONTH', 'floor')",
            ),
            ("CAST('1999-5-1 3:04' AS TIMESTAMP)", "DATETIME('1999-05-01 03:04:00')"),
            (
                "CAST('1999-5-1 3:04:05.25' AS TIMESTAMP)",
                "DATETIME('1999-05-01 03:04:05.25')",
            ),
            ("CAST('1999-5-1' AS TIMESTAMP)", "DATETIME('1999-05-01')"),
        ):
            with self.subTest(source=source):
                self.assertEqual(
                    parse_one(f"SELECT {source}", read="duckdb").sql("sqlite"),
                    f"SELECT {expected}",
                )

    def test_invalid_date_literals_are_left_unchanged(self):
        for literal in (
            "1999-13-01",
            "1999-2-30",
            "0-1-1",
            "1999-5",
            "1999/5/1",
            "May 1",
            "1999-5-1x",
        ):
            with self.subTest(literal=literal):
                self.assertEqual(
                    parse_one(f"SELECT CAST('{literal}' AS DATE)", read="duckdb").sql("sqlite"),
                    f"SELECT DATE('{literal}')",
                )

    def test_unpadded_literal_compared_with_a_date_column(self):
        from sqlglot.benchbox.rewrites import mark_date_columns

        marked = mark_date_columns(
            parse_one(
                "SELECT 1 FROM t WHERE d = '1999-2-1' AND d IN ('1999-2-1', 'x', '2000-1-1') "
                "AND d BETWEEN '1999-2-1' AND '1999-12-3' AND '1999-2-1' < d AND d <> '1999-2-1' "
                "AND other = '1999-2-1'",
                read="duckdb",
            ),
            ["d"],
        )
        self.assertEqual(
            marked.sql("sqlite"),
            "SELECT 1 FROM t WHERE d = '1999-02-01' AND d IN ('1999-02-01', 'x', '2000-01-01') "
            "AND d BETWEEN '1999-02-01' AND '1999-12-03' AND '1999-02-01' < d AND d <> '1999-02-01' "
            "AND other = '1999-2-1'",
        )
        self.assertEqual(
            parse_one("SELECT 1 FROM t WHERE d = '1999-2-1'", read="duckdb").sql("sqlite"),
            "SELECT 1 FROM t WHERE d = '1999-2-1'",
        )

    def test_unpadded_date_literals_match_duckdb_execution(self):
        from sqlglot.benchbox.rewrites import mark_date_columns

        rows = ("1999-01-31", "1999-02-01", "1999-02-15", "1999-05-01", "1999-12-01", "2000-02-01")
        queries = [
            "SELECT COUNT(*) FROM t WHERE d BETWEEN CAST('1999-2-01' AS DATE) "
            "AND CAST('1999-2-01' AS DATE) + INTERVAL '60' DAY",
            "SELECT COUNT(*) FROM t WHERE d >= DATE '1999-2-1' AND d < DATE '1999-5-1'",
            "SELECT COUNT(*) FROM t WHERE d = '1999-2-1'",
            "SELECT COUNT(*) FROM t WHERE d IN ('1999-2-1', '1999-5-1', '2000-2-1')",
            "SELECT COUNT(*) FROM t WHERE d BETWEEN '1999-2-1' AND '1999-5-1'",
            "SELECT COUNT(*) FROM t WHERE d > '1999-2-1' AND d < '1999-12-1'",
        ]
        # A month offset clamps with SQLite's 'floor' modifier, which needs SQLite 3.46
        if sqlite3.sqlite_version_info >= (3, 46):
            queries.append(
                "SELECT COUNT(*) FROM t WHERE d <= CAST('1999-12-1' AS DATE) - INTERVAL '1' MONTH"
            )
        for query in queries:
            outputs = {}
            for engine in ("sqlite", "duckdb"):
                with engines.connect(engine) as connection:
                    column = "TEXT" if engine == "sqlite" else "DATE"
                    connection.execute(f"CREATE TABLE t (d {column})")
                    for row in rows:
                        connection.execute(f"INSERT INTO t VALUES ('{row}')")
                    tree = mark_date_columns(parse_one(query, read="duckdb"), ["d"])
                    outputs[engine] = [
                        tuple(row)
                        for row in connection.execute(
                            tree.sql(engine, unsupported_level=ErrorLevel.RAISE)
                        )
                    ]
            with self.subTest(query=query):
                self.assertEqual(outputs["sqlite"], outputs["duckdb"])
                self.assertGreater(outputs["duckdb"][0][0], 0)

    def test_create_index_drops_null_ordering(self):
        for source in ("duckdb", "netezza", "postgres"):
            with self.subTest(source=source):
                self.assertEqual(
                    parse_one("CREATE INDEX idx_a ON tbl (c1, c2 DESC)", read=source).sql("sqlite"),
                    "CREATE INDEX idx_a ON tbl(c1, c2 DESC)",
                )
        self.assertEqual(
            parse_one("SELECT a FROM t ORDER BY a", read="duckdb").sql("sqlite"),
            "SELECT a FROM t ORDER BY a NULLS LAST",
        )

    @requires_engine("sqlite")
    def test_create_index_without_null_ordering_executes(self):
        ddl = parse_one("CREATE INDEX idx_a ON t (k, v DESC)", read="duckdb").sql("sqlite")
        self.assertNotIn("NULLS", ddl)
        with engines.connect("sqlite") as connection:
            connection.execute("CREATE TABLE t (k INTEGER, v TEXT)")
            connection.execute("INSERT INTO t VALUES (1, 'a'), (NULL, 'b'), (2, 'c')")
            connection.execute(ddl)
            (count,) = connection.execute("SELECT COUNT(*) FROM t")[0]
        self.assertEqual(count, 3)
