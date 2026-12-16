"""Native document-column access: ``native_documents`` and what each generator writes for it.

``native_documents(tree, columns)`` flags the extractions of the named columns as native and turns
``CAST(<text> AS JSON)`` into ``ParseJSON``. The generators of Spark, PostgreSQL, Redshift, ClickHouse,
Doris and BigQuery then write the engine's own syntax; Snowflake and Databricks already wrote theirs.
Execution on PySpark, chDB, PostgreSQL and Doris is in ``tests/test_benchbox_documents_engines.py``;
Snowflake, Redshift and BigQuery have no engine in CI (``downstream/ENGINE-GAPS.md``), so their text
is asserted here. Unflagged extractions keep their JSON-text output in every dialect.
"""

import unittest

import sqlglot
from sqlglot import exp
from sqlglot.benchbox.documents import native_documents, path_segments
from sqlglot.errors import ErrorLevel, UnsupportedError
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify

SOURCE = (
    "SELECT data ->> 'kind' AS k, CAST(data ->> 'n' AS BIGINT) AS n, "
    "CAST(data -> 'a' ->> 'b' AS DOUBLE PRECISION) AS ab, data -> 'a' AS raw, "
    "data ->> 'Mixed Key' AS mk, t.data ->> 'it''s, odd' AS odd FROM t WHERE data ->> 'kind' = 'a'"
)

NATIVE = {
    "snowflake": (
        "SELECT CAST(GET_PATH(data, 'kind') AS VARCHAR) AS k, CAST(GET_PATH(data, 'n') AS BIGINT) AS n, "
        "CAST(GET_PATH(data, 'a.b') AS DOUBLE) AS ab, GET_PATH(data, 'a') AS raw, "
        "CAST(GET_PATH(data, '[\"Mixed Key\"]') AS VARCHAR) AS mk, "
        "CAST(GET_PATH(t.data, '[\"it\\'s, odd\"]') AS VARCHAR) AS odd "
        "FROM t WHERE CAST(GET_PATH(data, 'kind') AS VARCHAR) = 'a'"
    ),
    "databricks": (
        "SELECT CAST(data:kind AS STRING) AS k, CAST(data:n AS BIGINT) AS n, "
        'CAST(data:a.b AS DOUBLE) AS ab, data:a AS raw, CAST(data:["Mixed Key"] AS STRING) AS mk, '
        "CAST(t.data:[\"it's, odd\"] AS STRING) AS odd FROM t WHERE CAST(data:kind AS STRING) = 'a'"
    ),
    "spark": (
        "SELECT VARIANT_GET(data, '$.kind', 'string') AS k, VARIANT_GET(data, '$.n', 'bigint') AS n, "
        "VARIANT_GET(data, '$.a.b', 'double') AS ab, VARIANT_GET(data, '$.a', 'variant') AS raw, "
        "VARIANT_GET(data, '$[\\'Mixed Key\\']', 'string') AS mk, "
        "VARIANT_GET(t.data, '$[\"it\\'s, odd\"]', 'string') AS odd "
        "FROM t WHERE VARIANT_GET(data, '$.kind', 'string') = 'a'"
    ),
    "postgres": (
        "SELECT data ->> 'kind' AS k, CAST(data ->> 'n' AS BIGINT) AS n, "
        "CAST(data #>> '{a,b}' AS DOUBLE PRECISION) AS ab, data -> 'a' AS raw, "
        "data ->> 'Mixed Key' AS mk, t.data ->> 'it''s, odd' AS odd FROM t WHERE data ->> 'kind' = 'a'"
    ),
    "redshift": (
        "SELECT CAST(data.kind AS VARCHAR(MAX)) AS k, CAST(data.n AS BIGINT) AS n, "
        'CAST(data.a.b AS DOUBLE PRECISION) AS ab, data.a AS "raw", '
        'CAST(data."Mixed Key" AS VARCHAR(MAX)) AS mk, CAST(t.data."it\'s, odd" AS VARCHAR(MAX)) AS odd '
        "FROM t WHERE CAST(data.kind AS VARCHAR(MAX)) = 'a'"
    ),
    "clickhouse": (
        "SELECT COALESCE(CAST(data.kind AS Nullable(String)), nullIf(toString(data.^kind), '{}')) AS k, "
        "CAST(data.n AS Nullable(Int64)) AS n, CAST(data.a.b AS Nullable(Float64)) AS ab, "
        "JSONExtractRaw(data, 'a') AS raw, "
        'COALESCE(CAST(data."Mixed Key" AS Nullable(String)), nullIf(toString(data.^"Mixed Key"), \'{}\')) AS mk, '
        "COALESCE(CAST(t.data.\"it's, odd\" AS Nullable(String)), nullIf(toString(t.data.^\"it's, odd\"), '{}')) AS odd "
        "FROM t WHERE COALESCE(CAST(data.kind AS Nullable(String)), nullIf(toString(data.^kind), '{}')) = 'a'"
    ),
    "doris": (
        "SELECT CAST(`data`['kind'] AS STRING) AS k, CAST(`data`['n'] AS BIGINT) AS n, "
        "CAST(`data`['a']['b'] AS DOUBLE) AS ab, `data`['a'] AS raw, CAST(`data`['Mixed Key'] AS STRING) AS mk, "
        "CAST(t.`data`['it''s, odd'] AS STRING) AS odd FROM t WHERE CAST(`data`['kind'] AS STRING) = 'a'"
    ),
    "bigquery": (
        "SELECT JSON_VALUE(data, '$.kind') AS k, CAST(JSON_VALUE(data, '$.n') AS INT64) AS n, "
        "CAST(JSON_VALUE(data, '$.a.b') AS FLOAT64) AS ab, JSON_QUERY(data, '$.a') AS raw, "
        "JSON_VALUE(data, '$.\"Mixed Key\"') AS mk, JSON_VALUE(t.data, '$.\"it\\'s, odd\"') AS odd "
        "FROM t WHERE JSON_VALUE(data, '$.kind') = 'a'"
    ),
}

PARSE = {
    "snowflake": "PARSE_JSON(x)",
    "databricks": "PARSE_JSON(x)",
    "spark": "PARSE_JSON(x)",
    "postgres": "CAST(x AS JSON)",
    "redshift": "JSON_PARSE(x)",
    "clickhouse": "CAST(x AS JSON)",
    "doris": "CAST(x AS VARIANT)",
    "bigquery": "PARSE_JSON(x)",
}


def document(sql, dialect="postgres", columns=("data",), **kwargs):
    return native_documents(sqlglot.parse_one(sql, read=dialect), columns, **kwargs)


class TestGeneratedSyntax(unittest.TestCase):
    def test_extraction_in_every_dialect(self):
        tree = document(SOURCE)
        for dialect, expected in NATIVE.items():
            with self.subTest(dialect=dialect):
                self.assertEqual(tree.sql(dialect), expected)

    def test_parse_json_in_every_dialect(self):
        tree = document("SELECT CAST(x AS JSON)")
        for dialect, expected in PARSE.items():
            with self.subTest(dialect=dialect):
                self.assertEqual(tree.sql(dialect), f"SELECT {expected}")

    def test_nested_path_uses_path_operators_on_postgres(self):
        self.assertEqual(
            document("SELECT data -> 'a' -> 0 ->> 'c' FROM t").sql("postgres"),
            "SELECT data #>> '{a,0,c}' FROM t",
        )
        self.assertEqual(
            document("SELECT data -> 'a' -> 'b' FROM t").sql("postgres"),
            "SELECT data #> '{a,b}' FROM t",
        )
        self.assertEqual(
            document("SELECT data -> 0 FROM t").sql("postgres"), "SELECT data -> 0 FROM t"
        )

    def test_postgres_path_literal_quotes_what_an_array_literal_needs(self):
        for key, element in (
            ("a b", '"a b"'),
            ("a,b", '"a,b"'),
            ('q"t', '"q\\"t"'),
            ("back\\slash", '"back\\\\slash"'),
            ("null", '"null"'),
            ("{x}", '"{x}"'),
        ):
            with self.subTest(key=key):
                tree = exp.JSONExtractScalar(
                    this=exp.column("data"),
                    expression=exp.JSONPath(
                        expressions=[
                            exp.JSONPathRoot(),
                            exp.JSONPathKey(this="a"),
                            exp.JSONPathKey(this=key),
                        ]
                    ),
                )
                self.assertEqual(
                    native_documents(tree, ["data"]).sql("postgres"),
                    f"data #>> '{{a,{element}}}'",
                )

    def test_spark_quotes_keys_in_the_variant_path(self):
        for key, path in (
            ("plain_1", "$.plain_1"),
            ("two words", "$['two words']"),
            ("it's", '$["it\'s"]'),
            ("1st", "$['1st']"),
        ):
            with self.subTest(key=key):
                tree = exp.JSONExtractScalar(
                    this=exp.column("data"),
                    expression=exp.JSONPath(
                        expressions=[exp.JSONPathRoot(), exp.JSONPathKey(this=key)]
                    ),
                )
                sql = native_documents(tree, ["data"]).sql("spark")
                self.assertIn(exp.Literal.string(path).sql("spark"), sql)

    def test_spark_key_with_both_quotes_is_not_native(self):
        tree = exp.JSONExtract(
            this=exp.column("data"),
            expression=exp.JSONPath(
                expressions=[exp.JSONPathRoot(), exp.JSONPathKey(this="a'\"b")]
            ),
        )
        self.assertNotIn("VARIANT_GET", native_documents(tree, ["data"]).sql("spark"))

    def test_spark_types_come_from_the_cast(self):
        tree = document(
            "SELECT CAST(data ->> 'a' AS DECIMAL(10, 2)), CAST(data ->> 'b' AS BOOLEAN), "
            "CAST(data ->> 'c' AS DATE), CAST(data ->> 'd' AS INT) FROM t"
        )
        self.assertEqual(
            tree.sql("spark"),
            "SELECT VARIANT_GET(data, '$.a', 'decimal(10, 2)'), VARIANT_GET(data, '$.b', 'boolean'), "
            "VARIANT_GET(data, '$.c', 'date'), VARIANT_GET(data, '$.d', 'int') FROM t",
        )

    def test_spark_try_cast_and_databricks_are_unchanged(self):
        tree = document("SELECT TRY_CAST(data ->> 'a' AS INT) FROM t")
        self.assertEqual(
            tree.sql("spark"), "SELECT TRY_CAST(VARIANT_GET(data, '$.a', 'string') AS INT) FROM t"
        )
        self.assertEqual(
            tree.sql("databricks"), "SELECT TRY_CAST(CAST(data:a AS STRING) AS INT) FROM t"
        )

    def test_clickhouse_arrays_start_at_one_and_read_leaves_only(self):
        tree = document("SELECT data -> 'a' -> 0 ->> 'c', CAST(data ->> 'n' AS INT) FROM t")
        self.assertEqual(
            tree.sql("clickhouse"),
            "SELECT CAST(data.a[1].c AS Nullable(String)), CAST(data.n AS Nullable(Int32)) FROM t",
        )

    def test_clickhouse_text_read_puts_the_caret_before_the_whole_path(self):
        for sql, path in (
            ("SELECT data ->> 'a' FROM t", "a"),
            ("SELECT data -> 'a' ->> 'b' FROM t", "a.b"),
            ("SELECT data -> 'a' -> 'd' ->> 'e' FROM t", "a.d.e"),
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    document(sql).sql("clickhouse"),
                    f"SELECT COALESCE(CAST(data.{path} AS Nullable(String)), "
                    f"nullIf(toString(data.^{path}), '{{}}')) FROM t",
                )

    def test_clickhouse_key_with_a_dot_is_not_a_subcolumn(self):
        # A dot in a key is a path separator in a subcolumn name, so the old text function is kept
        sql = document("SELECT data ->> 'a.b' FROM t").sql("clickhouse")
        self.assertEqual(
            sql, "SELECT JSONExtract(JSONExtractRaw(data, 'a.b'), 'Nullable(String)') FROM t"
        )

    def test_redshift_quotes_upper_case_keys(self):
        self.assertEqual(
            document("SELECT data -> 'Kind' -> 'kind_2' FROM t").sql("redshift"),
            'SELECT data."Kind".kind_2 FROM t',
        )

    def test_redshift_and_clickhouse_need_a_column(self):
        # A subcolumn is read off a column, not off the result of PARSE_JSON
        tree = document("SELECT PARSE_JSON(x) -> 'a' FROM t", dialect="snowflake")
        self.assertNotIn("data.a", tree.sql("redshift"))

    def test_doris_array_subscript_is_unsupported(self):
        tree = document("SELECT data -> 'a' -> 0 FROM t")
        with self.assertRaises(UnsupportedError):
            tree.sql("doris", unsupported_level=ErrorLevel.RAISE)

    def test_bigquery_raw_extraction_is_json_query(self):
        self.assertEqual(
            document("SELECT data -> 'a' -> 0 FROM t").sql("bigquery"),
            "SELECT JSON_QUERY(data, '$.a[0]') FROM t",
        )

    def test_a_text_cast_is_plain_on_each_engine(self):
        # CAST(<flagged extraction> AS TEXT) is the shape Snowflake's `data:kind::string` parses to
        tree = document("SELECT data ->> 'kind' FROM t")
        self.assertIsInstance(tree.selects[0], exp.Cast)
        self.assertEqual(tree.selects[0].to.this, exp.DType.TEXT)
        for snowflake_sql, postgres_sql in (
            ("SELECT data:kind::string FROM t", "SELECT data ->> 'kind' FROM t"),
            ("SELECT data:a.b::string FROM t", "SELECT data -> 'a' ->> 'b' FROM t"),
            ("SELECT data:n::int FROM t", "SELECT CAST(data ->> 'n' AS INT) FROM t"),
        ):
            with self.subTest(sql=snowflake_sql):
                self.assertEqual(
                    sqlglot.parse_one(snowflake_sql, read="snowflake").selects[0],
                    document(postgres_sql).selects[0],
                )

    def test_bigquery_output_parses_back_to_json_value_and_json_query_nodes(self):
        tree = sqlglot.parse_one(NATIVE["bigquery"], read="bigquery")
        scalars = sorted(
            (e.this.sql("bigquery"), path_segments(e.expression))
            for e in tree.find_all(exp.JSONExtractScalar)
        )
        expected = [
            ("data", ["kind"]),
            ("data", ["n"]),
            ("data", ["a", "b"]),
            ("data", ["Mixed Key"]),
            ("t.data", ["it's, odd"]),
            ("data", ["kind"]),
        ]
        self.assertEqual(scalars, sorted(expected))
        self.assertTrue(
            all(e.args.get("scalar_only") for e in tree.find_all(exp.JSONExtractScalar))
        )
        queries = [path_segments(e.expression) for e in tree.find_all(exp.JSONExtract)]
        self.assertEqual(queries, [["a"]])


class TestUnflaggedOutputIsUnchanged(unittest.TestCase):
    """Parsed extractions keep their JSON-text output; only ``native_documents`` changes it."""

    def test_snowflake_colon_syntax_still_writes_json_text(self):
        sql = "SELECT v:a::STRING, v:a.b FROM data"
        tree = sqlglot.parse_one(sql, read="snowflake")
        expected = {
            "spark": "SELECT CAST(GET_JSON_OBJECT(v, '$.a') AS STRING), GET_JSON_OBJECT(v, '$.a.b') FROM data",
            "postgres": "SELECT CAST(JSON_EXTRACT_PATH(v, 'a') AS TEXT), JSON_EXTRACT_PATH(v, 'a', 'b') FROM data",
            "clickhouse": "SELECT JSONExtract(JSONExtractRaw(v, 'a'), 'Nullable(String)'), JSONExtractRaw(v, 'a', 'b') FROM data",
            "bigquery": "SELECT CAST(JSON_EXTRACT(v, '$.a') AS STRING), JSON_EXTRACT(v, '$.a.b') FROM data",
        }
        for dialect, text in expected.items():
            with self.subTest(dialect=dialect):
                self.assertEqual(tree.sql(dialect), text)

    def test_parse_json_feeding_a_text_function_is_still_dropped(self):
        tree = sqlglot.parse_one("""SELECT PARSE_JSON('{"a":1}'):a""", read="snowflake")
        self.assertEqual(tree.sql("spark"), """SELECT GET_JSON_OBJECT('{"a":1}', '$.a')""")
        self.assertEqual(tree.sql("doris"), """SELECT JSON_EXTRACT('{"a":1}', '$.a')""")

    def test_other_columns_are_not_touched(self):
        before = sqlglot.parse_one(
            "SELECT data ->> 'a', other ->> 'a', other -> 'b' FROM t", read="postgres"
        )
        tree = native_documents(before, ["data"])
        for dialect in ("postgres", "spark", "redshift", "clickhouse", "doris", "bigquery"):
            with self.subTest(dialect=dialect):
                for index in (1, 2):
                    self.assertEqual(
                        tree.selects[index].sql(dialect), before.selects[index].sql(dialect)
                    )

    def test_nothing_changes_without_columns(self):
        sql = "SELECT data ->> 'a', CAST(data -> 'b' AS INT), data #>> '{c,d}' FROM t"
        tree = sqlglot.parse_one(sql, read="postgres")
        out = native_documents(tree, [])
        self.assertEqual(out.sql("postgres"), tree.sql("postgres"))
        self.assertEqual(repr(out), repr(tree))


class TestNativeDocuments(unittest.TestCase):
    def test_match_is_by_name_at_any_qualifier(self):
        tree = document(
            "SELECT a.data ->> 'k', b.data ->> 'k', data ->> 'k', a.other ->> 'k' FROM a"
        )
        self.assertEqual(
            tree.sql("postgres"),
            "SELECT a.data ->> 'k', b.data ->> 'k', data ->> 'k', a.other ->> 'k' FROM a",
        )
        flagged = [e for e in tree.find_all(exp.JSONExtract) if e.meta.get("native_document")]
        self.assertEqual(len(flagged), 3)

    def test_source_dialects(self):
        for dialect, sql in (
            ("postgres", "SELECT data ->> 'kind' FROM t"),
            ("duckdb", "SELECT data ->> 'kind' FROM t"),
            ("mysql", "SELECT data ->> '$.kind' FROM t"),
            ("snowflake", "SELECT data:kind::string FROM t"),
            ("databricks", "SELECT data:kind::string FROM t"),
            ("bigquery", "SELECT JSON_VALUE(data, '$.kind') FROM t"),
        ):
            with self.subTest(dialect=dialect):
                tree = document(sql, dialect=dialect)
                self.assertEqual(
                    tree.sql("spark"), "SELECT VARIANT_GET(data, '$.kind', 'string') FROM t"
                )

    def test_chained_extractions_become_one_path(self):
        tree = document("SELECT data -> 'a' -> 'b' -> 0 -> 'c' FROM t")
        (extract,) = tree.find_all(exp.JSONExtract)
        self.assertEqual(
            [type(p).__name__ for p in extract.expression.expressions],
            ["JSONPathRoot", "JSONPathKey", "JSONPathKey", "JSONPathSubscript", "JSONPathKey"],
        )
        self.assertEqual(tree.sql("snowflake"), "SELECT GET_PATH(data, 'a.b[0].c') FROM t")

    def test_cast_of_a_scalar_read_drops_the_text_step(self):
        self.assertEqual(
            document("SELECT CAST(data ->> 'n' AS BIGINT) FROM t").sql("snowflake"),
            "SELECT CAST(GET_PATH(data, 'n') AS BIGINT) FROM t",
        )

    def test_shapes_that_are_not_plain_keys_are_left_alone(self):
        for sql, dialect in (
            ("SELECT data -> k FROM t", "postgres"),
            ("SELECT data -> (k || 'x') FROM t", "postgres"),
            ("SELECT JSON_EXTRACT(data, '$.a[*]') FROM t", "mysql"),
            ("SELECT JSON_EXTRACT(data, '$.a', '$.b') FROM t", "mysql"),
            ("SELECT data #>> '{a,b}' FROM t", "postgres"),
        ):
            with self.subTest(sql=sql):
                tree = sqlglot.parse_one(sql, read=dialect)
                self.assertEqual(repr(native_documents(tree, ["data"])), repr(tree))

    def test_cast_to_json_becomes_parse_json(self):
        tree = document(
            "SELECT CAST('{\"a\": 1}' AS JSON), CAST(x AS JSON), CAST(x || 'y' AS JSON) FROM t"
        )
        self.assertEqual(len(list(tree.find_all(exp.ParseJSON))), 3)
        self.assertFalse(list(tree.find_all(exp.Cast)))

    def test_cast_to_json_of_a_known_non_text_type_is_kept(self):
        tree = sqlglot.parse_one("SELECT CAST(x AS JSON), CAST(y AS JSON) FROM t", read="postgres")
        tree = annotate_types(
            qualify(tree, schema={"t": {"x": "TEXT", "y": "INT"}}, dialect="postgres"),
            schema={"t": {"x": "TEXT", "y": "INT"}},
            dialect="postgres",
        )
        out = native_documents(tree, [])
        self.assertEqual(len(list(out.find_all(exp.ParseJSON))), 1)
        self.assertEqual([c.this.name for c in out.find_all(exp.Cast)], ["y"])

    def test_other_casts_are_not_parses(self):
        sql = "SELECT CAST(x AS JSONB), TRY_CAST(x AS JSON), CAST(x AS TEXT) FROM t"
        tree = sqlglot.parse_one(sql, read="postgres")
        self.assertEqual(repr(native_documents(tree, ["data"])), repr(tree))

    def test_copy_semantics(self):
        tree = sqlglot.parse_one("SELECT data ->> 'a', CAST(x AS JSON) FROM t", read="postgres")
        before = repr(tree)

        out = native_documents(tree, ["data"])
        self.assertIsNot(out, tree)
        self.assertEqual(repr(tree), before)
        self.assertNotEqual(repr(out), before)

        same = native_documents(tree, ["data"], copy=False)
        self.assertIs(same, tree)
        self.assertNotEqual(repr(tree), before)

    def test_root_node_can_be_the_extraction(self):
        tree = exp.maybe_parse("data ->> 'a'", dialect="postgres")
        out = native_documents(tree, ["data"])
        self.assertIsInstance(out, exp.Cast)
        self.assertEqual(out.sql("spark"), "VARIANT_GET(data, '$.a', 'string')")

    def test_it_is_idempotent(self):
        once = document(SOURCE)
        twice = native_documents(once, ["data"])
        for dialect in NATIVE:
            with self.subTest(dialect=dialect):
                self.assertEqual(twice.sql(dialect), once.sql(dialect))

    def test_flag_survives_a_copy(self):
        tree = document("SELECT data ->> 'a' FROM t").copy()
        self.assertEqual(tree.sql("spark"), "SELECT VARIANT_GET(data, '$.a', 'string') FROM t")


class TestReviewFixes(unittest.TestCase):
    def test_postgres_infix_read_is_parenthesized_inside_operators(self):
        for sql, expected in (
            ("SELECT 'p' || data:a::string", "SELECT 'p' || (data ->> 'a')"),
            ("SELECT data:a::string || 'p'", "SELECT (data ->> 'a') || 'p'"),
            ("SELECT 'x' || data:a", "SELECT 'x' || (data -> 'a')"),
            ("SELECT 'x' || data:a.b::string", "SELECT 'x' || (data #>> '{a,b}')"),
            ("SELECT data:a::string = 'p'", "SELECT data ->> 'a' = 'p'"),
            ("SELECT data:a::string", "SELECT data ->> 'a'"),
        ):
            with self.subTest(sql=sql):
                out = document(sql, dialect="snowflake").sql("postgres")
                self.assertEqual(out, expected)
                back = sqlglot.parse_one(out, read="postgres").selects[0]
                if "||" in out:
                    self.assertIsInstance(back, exp.DPipe)
                    parts = [back.this, back.expression]
                    self.assertTrue(any(isinstance(p, exp.Paren) for p in parts))

    def test_unflagged_parse_json_is_unchanged(self):
        # Output of origin/main for the same tree
        tree = sqlglot.parse_one(
            "SELECT PARSE_JSON(x), JSON_FORMAT(PARSE_JSON(y))", read="snowflake"
        )
        for dialect, expected in {
            "spark": "SELECT x, y",
            "doris": "SELECT x, JSON_FORMAT(y)",
            "clickhouse": "SELECT PARSE_JSON(x), JSON_FORMAT(PARSE_JSON(y))",
            "databricks": "SELECT PARSE_JSON(x), PARSE_JSON(y)",
        }.items():
            with self.subTest(dialect=dialect):
                self.assertEqual(tree.sql(dialect), expected)

    def test_native_parse_json_needs_the_flag_and_spark_4(self):
        flagged = document("SELECT CAST(x AS JSON)")
        self.assertEqual(flagged.sql("spark"), "SELECT PARSE_JSON(x)")
        self.assertEqual(flagged.sql("spark, version=3.5"), "SELECT x")
        bare = exp.select(exp.ParseJSON(this=exp.column("x")))
        self.assertEqual(bare.sql("spark"), "SELECT x")
        self.assertEqual(bare.sql("doris"), "SELECT x")
        self.assertEqual(bare.sql("clickhouse"), "SELECT PARSE_JSON(x)")
        existing = native_documents(sqlglot.parse_one("SELECT PARSE_JSON(x)", read="snowflake"), [])
        self.assertEqual(existing.sql("spark"), "SELECT PARSE_JSON(x)")

    def test_flagged_parse_json_read_by_a_text_function_is_the_bare_text(self):
        tree = document("SELECT CAST(x AS JSON) ->> 'a' FROM t")
        # Unflagged extractor over a flagged parse: every target that lacks a text-reading PARSE_JSON writes x
        self.assertEqual(tree.sql("clickhouse"), "SELECT JSONExtractString(x, 'a') FROM t")
        self.assertEqual(tree.sql("spark"), "SELECT GET_JSON_OBJECT(x, '$.a') FROM t")
        self.assertEqual(tree.sql("doris"), "SELECT GET_JSON_STRING(x, '$.a') FROM t")

    def test_older_spark_keeps_json_text(self):
        tree = document("SELECT data ->> 'a', CAST(data ->> 'n' AS INT) FROM t")
        self.assertEqual(
            tree.sql("spark, version=3.5"),
            "SELECT CAST(GET_JSON_OBJECT(data, '$.a') AS STRING), "
            "CAST(GET_JSON_OBJECT(data, '$.n') AS INT) FROM t",
        )

    def test_safe_parse_is_native_only_where_a_safe_form_is_proven(self):
        tree = native_documents(sqlglot.parse_one("SELECT TRY_PARSE_JSON(x)", read="snowflake"), [])
        # Spark 4 has TRY_PARSE_JSON; ClickHouse and Doris keep what they wrote before the flag
        self.assertEqual(tree.sql("spark"), "SELECT TRY_PARSE_JSON(x)")
        self.assertEqual(tree.sql("spark, version=3.5"), "SELECT x")
        self.assertEqual(tree.sql("clickhouse"), "SELECT PARSE_JSON(x)")
        self.assertEqual(tree.sql("doris"), "SELECT x")
        self.assertEqual(tree.sql("snowflake"), "SELECT TRY_PARSE_JSON(x)")
        plain = native_documents(sqlglot.parse_one("SELECT PARSE_JSON(x)", read="snowflake"), [])
        self.assertEqual(plain.sql("spark"), "SELECT PARSE_JSON(x)")

    def test_empty_key_is_not_rewritten(self):
        tree = sqlglot.parse_one("SELECT data ->> '', data -> 'a' -> '' FROM t", read="postgres")
        self.assertEqual(repr(native_documents(tree, ["data"])), repr(tree))


if __name__ == "__main__":
    unittest.main()
