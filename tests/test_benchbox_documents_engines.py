"""Execute native document access on the engines that have a document type in CI.

Each engine creates a table with its native type (Spark ``VARIANT``, PostgreSQL ``JSONB`` and ``JSON``,
ClickHouse ``JSON``, Doris ``VARIANT``), inserts two documents through the ``ParseJSON`` form the
generator writes for ``CAST(<text> AS JSON)``, and reads them back through the extraction
``native_documents`` selects: a string, an integer, a nested integer, a key with a space, a JSON
``null`` and a missing key. Both reads of an absent value, the JSON ``null`` and the missing key, are
SQL ``NULL`` for a scalar read on every engine; the raw reads in ``RawNullReads`` show where the
engines differ. The source text is written once, in PostgreSQL syntax, and translated for each engine.

PySpark and chDB run in the ``in-process`` job, PostgreSQL in the ``postgres`` job and Doris in the
``doris`` job. Snowflake, Databricks, Redshift and BigQuery have no engine in CI
(``downstream/ENGINE-GAPS.md``); their text is asserted in ``tests/test_benchbox_documents.py``.
"""

import re
import shutil
import tempfile
import unittest
from decimal import Decimal

import sqlglot
from sqlglot.benchbox.documents import native_documents
from tests import engines
from tests.engines import requires_engine

FIRST = '{"kind": "a", "n": 5, "a": {"b": 7}, "Mixed Key": "mk", "nul": null}'
SECOND = '{"other": 1}'

INSERTS = (
    f"INSERT INTO docs SELECT 1, CAST('{FIRST}' AS JSON)",
    f"INSERT INTO docs SELECT 2, CAST('{SECOND}' AS JSON)",
)
READ = (
    "SELECT id, data ->> 'kind' AS kind, CAST(data ->> 'n' AS BIGINT) AS n, "
    "CAST(data -> 'a' ->> 'b' AS BIGINT) AS ab, data ->> 'Mixed Key' AS mk, "
    "data ->> 'nul' AS nul, data ->> 'missing' AS missing FROM docs ORDER BY id"
)
FILTER = "SELECT id FROM docs WHERE data ->> 'kind' = 'a' ORDER BY id"
TOTAL = "SELECT SUM(CAST(data ->> 'n' AS BIGINT)) FROM docs"
RAW_NULLS = (
    "SELECT id, data -> 'nul' IS NULL AS json_null, data -> 'missing' IS NULL AS missing "
    "FROM docs ORDER BY id"
)

EXPECTED = [
    (1, "a", 5, 7, "mk", None, None),
    (2, None, None, None, None, None, None),
]


def translate(sql, dialect, read="postgres"):
    tree = native_documents(sqlglot.parse_one(sql, read=read), ["data"])
    return tree.sql(dialect)


def normalize(rows):
    """Engines return text (chDB), ``Decimal`` or ``int``; ``\\N`` is chDB's NULL."""

    def cell(value):
        if value == "\\N":
            return None
        if isinstance(value, Decimal):
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
            return int(value)
        return value

    return [tuple(cell(v) for v in row) for row in rows]


class DocumentExecution:
    """One document table per column type; subclasses name the engine, the types and how to connect."""

    DIALECT = ""
    COLUMN_TYPES = ()
    # Whether a raw read keeps a JSON null as a value (True) or reads it as SQL NULL (False)
    JSON_NULL_IS_A_VALUE = False

    def create(self, column_type):
        raise NotImplementedError

    def connection(self):
        raise NotImplementedError

    def loaded(self, run, column_type):
        run("DROP TABLE IF EXISTS docs")
        run(self.create(column_type))
        for statement in INSERTS:
            run(translate(statement, self.DIALECT))

    def test_scalar_reads(self):
        for column_type in self.COLUMN_TYPES:
            with self.subTest(column_type=column_type), self.connection() as run:
                self.loaded(run, column_type)
                self.assertEqual(normalize(run(translate(READ, self.DIALECT))), EXPECTED)

    def test_filter_and_aggregate_on_a_text_read(self):
        for column_type in self.COLUMN_TYPES:
            with self.subTest(column_type=column_type), self.connection() as run:
                self.loaded(run, column_type)
                self.assertEqual(normalize(run(translate(FILTER, self.DIALECT))), [(1,)])
                self.assertEqual(normalize(run(translate(TOTAL, self.DIALECT))), [(5,)])


class RawNullReads:
    """A JSON null read raw is a value on some engines and SQL NULL on others; a missing key is NULL."""

    def test_raw_read_of_json_null_and_missing_key(self):
        for column_type in self.COLUMN_TYPES:
            with self.subTest(column_type=column_type), self.connection() as run:
                self.loaded(run, column_type)
                rows = normalize(run(translate(RAW_NULLS, self.DIALECT)))
                json_null = [bool(int(r[1])) for r in rows]
                missing = [bool(int(r[2])) for r in rows]
                self.assertEqual(missing, [True, True])
                self.assertEqual(json_null, [not self.JSON_NULL_IS_A_VALUE, True])


@requires_engine("pyspark")
class TestSparkVariant(RawNullReads, DocumentExecution, unittest.TestCase):
    DIALECT = "spark"
    COLUMN_TYPES = ("VARIANT",)
    JSON_NULL_IS_A_VALUE = True

    def create(self, column_type):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        return f"CREATE TABLE docs (id INT, data {column_type}) USING parquet LOCATION '{self.directory}'"

    def connection(self):
        return _Runner("pyspark")

    def test_safe_parse_returns_null_for_malformed_text(self):
        # Snowflake TRY_PARSE_JSON is written as Spark's TRY_PARSE_JSON, which does not raise
        sql = translate(
            "SELECT TRY_PARSE_JSON('{bad') IS NULL, "
            """data:a::int FROM (SELECT TRY_PARSE_JSON('{"a": 4}') AS data)""",
            "spark",
            read="snowflake",
        )
        self.assertIn("TRY_PARSE_JSON", sql)
        with self.connection() as run:
            self.assertEqual(run(sql), [(True, 4)])


@requires_engine("postgres")
class TestPostgresJsonb(RawNullReads, DocumentExecution, unittest.TestCase):
    DIALECT = "postgres"
    COLUMN_TYPES = ("JSONB", "JSON")
    JSON_NULL_IS_A_VALUE = True

    def create(self, column_type):
        return f"CREATE TABLE docs (id INT, data {column_type})"

    def connection(self):
        return _Runner("postgres")

    def test_path_operators_run_on_json_and_jsonb(self):
        # A path of one key is `->>`, a longer one `#>>` with the keys quoted for an array literal
        for column_type in self.COLUMN_TYPES:
            with self.subTest(column_type=column_type), self.connection() as run:
                run("DROP TABLE IF EXISTS docs")
                run(self.create(column_type))
                run(
                    translate(
                        """INSERT INTO docs SELECT 1, CAST('{"a": {"b, c": {"d\\"e": "deep"}}, "k": [10, {"z": "w"}]}' AS JSON)""",
                        "postgres",
                    )
                )
                rows = run(
                    translate(
                        """SELECT data -> 'a' -> 'b, c' ->> 'd"e', CAST(data -> 'k' ->> 0 AS INT), """
                        "data -> 'k' -> 1 ->> 'z' FROM docs",
                        "postgres",
                    )
                )
                self.assertEqual(rows, [("deep", 10, "w")])


@requires_engine("chdb")
class TestClickHouseJson(DocumentExecution, unittest.TestCase):
    DIALECT = "clickhouse"
    COLUMN_TYPES = ("JSON",)

    @classmethod
    def tearDownClass(cls):
        # chDB allows one connection per process; later tests use chdb.query
        session = cls.__dict__.get("session")
        if session is not None:
            session.cleanup()

    def create(self, column_type):
        return f"CREATE TABLE docs (id Int32, data {column_type}) ENGINE = Memory"

    def test_object_leaf_and_missing_reads(self):
        # `data.a` is NULL when `a` holds an object (it needs `data.^a`), so a text read falls back to the
        # serialized object; a missing key stays NULL. A raw read keeps the JSON text function.
        with self.connection() as run:
            self.loaded(run, "JSON")
            rows = run(
                translate(
                    "SELECT id, data ->> 'kind', data ->> 'a', data ->> 'missing', data ->> 'nul', "
                    "data -> 'a', data -> 'kind', data -> 'missing' FROM docs ORDER BY id",
                    "clickhouse",
                )
            )
        self.assertEqual(
            normalize(rows),
            [
                (1, "a", '{"b":7}', None, None, '{"b":7}', '"a"', ""),
                (2, None, None, None, None, "", "", ""),
            ],
        )

    def test_flagged_parse_read_by_a_text_function_is_the_bare_text(self):
        sql = translate("SELECT CAST('{\"a\": \"v\"}' AS JSON) ->> 'a'", "clickhouse")
        self.assertIn("JSONExtractString('", sql)
        self.assertNotIn("PARSE_JSON", sql)
        with self.connection() as run:
            self.assertEqual(run(sql), [("v",)])

    def test_nested_object_text_reads(self):
        # The caret goes before the whole path: `data.^a.b` is the object, `data.a.^b` is always empty
        with self.connection() as run:
            run("DROP TABLE IF EXISTS docs")
            run(self.create("JSON"))
            run(
                translate(
                    """INSERT INTO docs SELECT 1, CAST('{"a": {"b": {"c": 1}, "leaf": "x", "nul": null, "p, q": {"r": 2}, "d": {"e": {"f": "deep"}, "s": "y"}}}' AS JSON)""",
                    "clickhouse",
                )
            )
            run(
                translate(
                    """INSERT INTO docs SELECT 2, CAST('{"other": 1}' AS JSON)""", "clickhouse"
                )
            )
            rows = run(
                translate(
                    "SELECT data -> 'a' ->> 'b', data -> 'a' ->> 'leaf', data -> 'a' ->> 'nul', "
                    "data -> 'a' ->> 'missing', data -> 'a' -> 'd' ->> 'e', data -> 'a' -> 'd' ->> 's', "
                    "data -> 'a' ->> 'p, q', data -> 'a' -> 'd' -> 'e' ->> 'f' FROM docs ORDER BY id",
                    "clickhouse",
                )
            )
        self.assertEqual(
            normalize(rows),
            [
                ('{"c":1}', "x", None, None, '{"f":"deep"}', "y", '{"r":2}', "deep"),
                (None,) * 8,
            ],
        )

    def test_array_subscripts_and_a_key_with_a_comma(self):
        # JSON paths count arrays from 0, ClickHouse subcolumns from 1; the generator shifts the index
        with self.connection() as run:
            run("DROP TABLE IF EXISTS docs")
            run(self.create("JSON"))
            run(
                translate(
                    """INSERT INTO docs SELECT 1, CAST('{"a": {"b, c": {"x": "deep"}}, "k": [10, {"z": "w"}]}' AS JSON)""",
                    "clickhouse",
                )
            )
            rows = run(
                translate(
                    "SELECT data -> 'a' -> 'b, c' ->> 'x', CAST(data -> 'k' ->> 0 AS INT), "
                    "data -> 'k' -> 1 ->> 'z', CAST(data -> 'k' ->> 5 AS INT) FROM docs",
                    "clickhouse",
                )
            )
        self.assertEqual(normalize(rows), [("deep", 10, "w", None)])

    def connection(self):
        cls = type(self)
        if "session" not in cls.__dict__:
            from chdb import session

            cls.session = session.Session()
        return _Runner(
            "chdb",
            lambda sql: [
                tuple(line.split("\t"))
                for line in str(cls.session.query(sql, "TabSeparated")).rstrip("\n").split("\n")
                if line
            ],
        )


@requires_engine("doris")
class TestDorisVariant(DocumentExecution, unittest.TestCase):
    DIALECT = "doris"
    COLUMN_TYPES = ("VARIANT",)

    def create(self, column_type):
        return (
            f"CREATE TABLE docs (id INT, `data` {column_type}) DUPLICATE KEY(id) "
            "DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES ('replication_num' = '1')"
        )

    def connection(self):
        return _Runner(
            "doris", setup=("CREATE DATABASE IF NOT EXISTS document_tests", "USE document_tests")
        )


class _Runner:
    """``with _Runner(engine) as run: run(sql)`` returns the rows, on a connection or a custom runner."""

    def __init__(self, engine, runner=None, setup=()):
        self.engine = engine
        self.runner = runner
        self.setup = setup
        self.connection = None

    def __enter__(self):
        if self.runner is not None:
            return self.runner
        self.connection = engines.connect(self.engine)
        for statement in self.setup:
            self.connection.execute(statement)
        return self.connection.execute

    def __exit__(self, *exc):
        if self.connection is not None:
            self.connection.close()


if __name__ == "__main__":
    unittest.main()
