"""Native access to document columns (``VARIANT``, ``JSONB``, ``SUPER``, ``JSON``).

SQLGlot already has a shape for native semi-structured extraction: Snowflake's ``data:kind`` parses
to ``JSONExtract(..., variant_extract=True, requires_json=True)``. Most generators ignore it and
write the JSON-text functions instead (``GET_JSON_OBJECT``, ``JSON_EXTRACT_PATH``,
``JSONExtractRaw``, ``JSON_EXTRACT``), which fail or return the wrong thing on a column that is not
text. Whether a column is a document column is the caller's knowledge, not the SQL's: a parsed
``v:a`` may read JSON text or a ``VARIANT``. ``native_documents`` therefore adds the meta flag
``native_document`` to the extractions of the columns the caller names, and the generators of Spark,
PostgreSQL, Redshift, ClickHouse (text and typed reads only), Doris and BigQuery write flagged extractions in each engine's own
syntax. Unflagged extractions, parsed from any dialect, keep their JSON-text output. The functions
here name no table, column or benchmark.

Missing versus JSON ``null``, as each engine returns it for a scalar read:

* Snowflake, Databricks, Spark (``VARIANT_GET``), PostgreSQL (``->>``), BigQuery (``JSON_VALUE``):
  a missing key and a JSON ``null`` both read as SQL ``NULL``. PostgreSQL ``->`` and BigQuery
  ``JSON_QUERY`` keep JSON ``null`` as a value, which is why a text read uses ``->>``.
* Redshift ``SUPER``: ``data.missing`` is ``NULL``; a JSON ``null`` is a ``SUPER`` null that
  ``CAST`` turns into SQL ``NULL``.
* ClickHouse ``JSON``: both read as ``NULL`` only through ``Nullable`` casts, which the generator
  writes; a bare ``CAST(data.x AS String)`` turns ``NULL`` into ``''`` and ``AS Int64`` into ``0``.
* Doris ``VARIANT``: the type has no separate JSON ``null``; both read as SQL ``NULL``.
"""

from __future__ import annotations

import re
import typing as t
from collections.abc import Collection

from sqlglot import exp

if t.TYPE_CHECKING:
    from sqlglot.generator import Generator

E = t.TypeVar("E", bound=exp.Expr)

Segment = t.Union[str, int]
Renderer = t.Callable[["Generator", exp.Expr, list[Segment]], t.Optional[str]]
Transform = t.Callable[..., str]

NATIVE_DOCUMENT = "native_document"

_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LOWER_KEY = re.compile(r"[a-z_][a-z0-9_]*")
_EXTRACTORS = (
    exp.JSONExtract,
    exp.JSONExtractScalar,
    exp.JSONExtractArray,
    exp.JSONBExtract,
    exp.JSONBExtractScalar,
)
# Arguments a plain two-argument extraction never sets; anything else is another shape.
_EXTRACT_EXTRAS = ("expressions", "json_query", "option", "quote", "on_condition", "emits")


def is_native_marker(expression: exp.Expr) -> bool:
    """True for the ``JSONExtract`` that ``native_documents`` flagged as reading a document column."""
    return (
        isinstance(expression, exp.JSONExtract)
        and bool(expression.args.get("variant_extract"))
        and bool(expression.args.get("requires_json"))
        and bool(expression.meta.get(NATIVE_DOCUMENT))
    )


def path_segments(path: exp.Expr) -> list[Segment] | None:
    """Keys (``str``) and subscripts (``int``) of a JSON path, or ``None`` for any other shape."""
    if not isinstance(path, exp.JSONPath):
        return None

    segments: list[Segment] = []
    for part in path.expressions:
        if isinstance(part, exp.JSONPathRoot):
            continue
        if isinstance(part, exp.JSONPathKey) and isinstance(part.this, str) and part.this:
            segments.append(part.this)
        elif isinstance(part, exp.JSONPathSubscript) and isinstance(part.this, int):
            segments.append(part.this)
        else:
            return None
    return segments


def native_extract(expression: exp.Expr) -> tuple[exp.Expr, list[Segment]] | None:
    """``(document, segments)`` for a flagged extraction of plain keys and subscripts.

    Flagged extractions nested in each other (``data:a:b``) are flattened into one path. ``None``
    means the node is not flagged or its path has a wildcard, slice or other non-plain part, and
    the generator writes it as it did before.
    """
    if not is_native_marker(expression):
        return None

    segments = path_segments(expression.expression)
    if not segments:
        return None

    base = expression.this
    if is_native_marker(base):
        inner = native_extract(base)
        if inner is None:
            return None
        base, segments = inner[0], [*inner[1], *segments]
    return base, segments


def native_cast(expression: exp.Cast) -> tuple[exp.Expr, list[Segment], exp.DataType] | None:
    """``(document, segments, type)`` for ``CAST(<flagged extraction> AS <scalar type>)``."""
    if type(expression) is not exp.Cast:
        return None

    to = expression.to
    if to.is_type(exp.DType.JSON, exp.DType.JSONB, exp.DType.VARIANT, exp.DType.SUPER):
        return None
    if to.args.get("nested"):
        return None

    native = native_extract(expression.this)
    return (*native, to) if native else None


def is_native_parse(expression: exp.ParseJSON, safe: bool = False) -> bool:
    """True for a ``ParseJSON`` that ``native_documents`` flagged and no unflagged JSON-text function reads.

    A safe parse (Snowflake ``TRY_PARSE_JSON``) returns NULL on malformed input. A target that has
    no proven safe form passes ``safe=False`` and keeps its previous output for it.
    """
    return (
        bool(expression.meta.get(NATIVE_DOCUMENT))
        and not feeds_json_text(expression)
        and (safe or not expression.args.get("safe"))
    )


def feeds_json_text(expression: exp.ParseJSON) -> bool:
    """True when ``PARSE_JSON(x)`` is read by an unflagged JSON-text function, which wants text."""
    parent = expression.parent
    return isinstance(parent, _EXTRACTORS) and not is_native_marker(parent)


def parenthesize(self: Generator, expression: exp.Expr, sql: str) -> str:
    """Wrap an infix PostgreSQL read where an operator of the same precedence would regroup it.

    ``'p' || data ->> 'a'`` reads as ``('p' || data) ->> 'a'``: ``->``, ``->>`` and ``||`` share one
    precedence level. Comparisons and boolean connectors bind looser, so they need no parentheses.
    """
    parent = expression.parent
    if isinstance(parent, (exp.Unary, exp.Dot, exp.Bracket)) or (
        isinstance(parent, exp.Binary) and not isinstance(parent, (exp.Predicate, exp.Connector))
    ):
        return self.wrap(sql)
    return sql


def with_native_extract(render: Renderer, fallback: Transform, wrap: bool = False) -> Transform:
    """``JSONExtract`` handler writing flagged extractions with ``render`` and the rest with ``fallback``.

    A generator's ``TRANSFORMS`` entry wins over a ``jsonextract_sql`` method, so the entry it
    already has becomes the fallback. ``wrap`` parenthesizes an infix result inside an operator.
    """

    def _jsonextract_sql(self: Generator, expression: exp.JSONExtract) -> str:
        native = native_extract(expression)
        sql = render(self, *native) if native else None
        if sql is None:
            return fallback(self, expression)
        return parenthesize(self, expression, sql) if wrap else sql

    return _jsonextract_sql


def native_documents(expression: E, columns: Collection[str], copy: bool = True) -> E:
    """Flag extractions of the document ``columns`` as native and turn ``CAST(x AS JSON)`` into a parse.

    Every ``ParseJSON`` in the tree, existing or created, gets the same flag; an unflagged one is
    written as it always was.

    ``JSONExtract`` and ``JSONExtractScalar`` (PostgreSQL and DuckDB ``->`` and ``->>``, Snowflake
    ``GET_PATH``, ``JSON_EXTRACT`` ...) whose operand is a column named in ``columns``, at any table
    qualifier, or such an extraction, become ``JSONExtract(variant_extract=True, requires_json=True)``
    with the meta flag ``native_document``. A scalar extraction becomes
    ``CAST(<flagged extraction> AS TEXT)``, the shape Snowflake's ``data:kind::string`` parses to.
    ``CAST(<text> AS JSON)`` becomes ``ParseJSON``; a cast of an expression known not to be text
    keeps its cast. Extractions with a non-literal or non-plain path, with several paths or with
    JSON options are left as written.

    Column names match exactly. Nothing else is changed. With ``copy=False`` the tree is edited
    in place.
    """
    names = frozenset(columns)

    def targets(node: exp.Expr) -> bool:
        if isinstance(node, exp.Column):
            return node.name in names
        return isinstance(node, exp.JSONExtract) and plain(node) and targets(node.this)

    def plain(node: exp.Expr) -> bool:
        return not any(node.args.get(arg) for arg in _EXTRACT_EXTRAS) and bool(
            path_segments(node.expression)
        )

    def flag(node: exp.Expr) -> exp.JSONExtract | None:
        """The flagged extraction for ``node``, with chained paths joined, or ``None`` to leave it."""
        if is_native_marker(node) or not plain(node) or not targets(node.this):
            return None

        # An interior link of a chain follows the chain: one unconvertible link leaves all of it
        top = node
        while (
            isinstance(top.parent, (exp.JSONExtract, exp.JSONExtractScalar))
            and top.parent.this is top
        ):
            top = top.parent
        if top is not node and not (plain(top) and targets(top.this)):
            return None

        segments = t.cast(list[Segment], path_segments(node.expression))
        this = node.this
        while isinstance(this, exp.JSONExtract):
            segments = [*t.cast(list[Segment], path_segments(this.expression)), *segments]
            this = this.this

        flagged = exp.JSONExtract(
            this=this.copy(),
            expression=_json_path(segments),
            variant_extract=True,
            requires_json=True,
        )
        flagged.meta[NATIVE_DOCUMENT] = True
        return flagged

    def maybe_text(node: exp.Expr) -> bool:
        """A string literal, an expression typed as text, or one with no type information."""
        type_ = node.type
        return (
            node.is_string
            or type_ is None
            or type_.is_type(exp.DType.UNKNOWN, *exp.DataType.TEXT_TYPES)
        )

    def rewrite(node: exp.Expr) -> exp.Expr:
        if isinstance(node, (exp.JSONExtract, exp.JSONExtractScalar)):
            flagged = flag(node)
            if flagged is None:
                return node
            return (
                exp.cast(flagged, exp.DType.TEXT, copy=False)
                if isinstance(node, exp.JSONExtractScalar)
                else flagged
            )

        if type(node) is exp.Cast:
            if isinstance(node.this, exp.JSONExtractScalar):
                # CAST(data ->> 'n' AS BIGINT) reads the value as BIGINT; it needs no text step
                flagged = flag(node.this)
                if flagged is not None:
                    node.set("this", flagged)
            elif (
                node.to.is_type(exp.DType.JSON)
                and not node.to.expressions
                and maybe_text(node.this)
            ):
                parsed = exp.ParseJSON(this=node.this)
                parsed.meta[NATIVE_DOCUMENT] = True
                return parsed
        elif isinstance(node, exp.ParseJSON):
            node.meta[NATIVE_DOCUMENT] = True
        return node

    return t.cast(E, expression.transform(rewrite, copy=copy))


def _json_path(segments: list[Segment]) -> exp.JSONPath:
    return exp.JSONPath(
        expressions=[
            exp.JSONPathRoot(),
            *(
                exp.JSONPathSubscript(this=s) if isinstance(s, int) else exp.JSONPathKey(this=s)
                for s in segments
            ),
        ]
    )


def _identifier(key: str, lower: bool) -> exp.Identifier:
    """Quote a key unless it is a plain name (lower case only for case-folding engines)."""
    return exp.to_identifier(key, quoted=not (_LOWER_KEY if lower else _PLAIN_KEY).fullmatch(key))


def _navigation(
    base: exp.Expr, segments: list[Segment], *, lower: bool, dotted: bool
) -> exp.Expr | None:
    """``data.a.b[0]`` for engines that read a document column as a struct."""
    if not isinstance(base, exp.Column):
        return None

    node: exp.Expr = base.copy()
    for segment in segments:
        if isinstance(segment, int):
            node = exp.Bracket(this=node, expressions=[exp.Literal.number(segment)], offset=0)
        elif dotted and "." in segment:
            # ClickHouse reads a dot inside a key as a path separator
            return None
        else:
            node = exp.Dot(this=node, expression=_identifier(segment, lower))
    return node


def redshift_super(self: Generator, base: exp.Expr, segments: list[Segment]) -> str | None:
    """PartiQL navigation ``data.a.b[0]``; keys with upper case are quoted (see ``enable_case_sensitive_identifier``)."""
    node = _navigation(base, segments, lower=True, dotted=False)
    return None if node is None else self.sql(node)


def clickhouse_cast(
    self: Generator, base: exp.Expr, segments: list[Segment], to: exp.DataType
) -> str | None:
    """``CAST(data.a AS Nullable(T))``: without ``Nullable`` a missing field reads ``''`` or ``0``.

    ClickHouse stores only leaf paths in a ``JSON`` column: ``data.a`` is NULL when ``a`` holds an
    object, which ``data.^a`` returns. A text read therefore takes the leaf and falls back to the
    serialized sub-object, ``COALESCE(CAST(data.a.b AS Nullable(String)), NULLIF(toString(data.^a.b), '{}'))``
    (``exp.NestedJSONSelect``: the caret goes before the whole path, as upstream parses it).
    ``data.^a.b`` of a missing key is ``{}``, which the ``NULLIF`` turns back into NULL (an object that
    is itself ``{}`` reads NULL too). On chDB ``data.a.^b`` is accepted but always empty, and with an
    array subscript ``data.k[2].^z`` is a syntax error and ``data.^k[2].z`` fails in ``arrayElement``,
    so a path with a subscript reads the leaf only.
    """
    node = _navigation(base, segments, lower=False, dotted=True)
    if node is None:
        return None

    target = to.copy()
    target.set("nullable", True)
    leaf = exp.Cast(this=node, to=target)
    if not (to.is_type(*exp.DataType.TEXT_TYPES) and all(isinstance(s, str) for s in segments)):
        return self.sql(leaf)

    keys = [_identifier(str(s), False) for s in segments]
    sub_object = exp.NestedJSONSelect(
        this=base.copy(), expression=exp.Dot.build(keys) if len(keys) > 1 else keys[0]
    )
    text = exp.Anonymous(this="toString", expressions=[sub_object])
    fallback = exp.Nullif(this=text, expression=exp.Literal.string("{}"))
    return self.sql(exp.Coalesce(this=leaf, expressions=[fallback]))


def doris_variant(self: Generator, base: exp.Expr, segments: list[Segment]) -> str | None:
    """``data['a']['b']``; Doris addresses a VARIANT by key only, so a subscript is not native."""
    if any(isinstance(segment, int) for segment in segments):
        self.unsupported("Doris VARIANT has no array subscript; the path is written as JSON text")
        return None

    node = base.copy()
    for segment in segments:
        node = exp.Bracket(this=node, expressions=[exp.Literal.string(str(segment))])
    return self.sql(node)


def spark_variant_get(self: Generator, base: exp.Expr, segments: list[Segment]) -> str | None:
    """``VARIANT_GET(data, '$.a.b', 'variant')``."""
    return _variant_get(self, base, segments, "variant")


def spark_variant_cast(
    self: Generator, base: exp.Expr, segments: list[Segment], to: exp.DataType
) -> str | None:
    """``VARIANT_GET(data, '$.a.b', '<type>')``, which also reads SQL ``NULL`` for JSON ``null``."""
    return _variant_get(self, base, segments, self.sql(to).lower())


def _variant_get(
    self: Generator, base: exp.Expr, segments: list[Segment], type_: str
) -> str | None:
    if self.dialect.version < self.VARIANT_MIN_VERSION:  # type: ignore[attr-defined]
        return None

    path = "$"
    for segment in segments:
        if isinstance(segment, int):
            path += f"[{segment}]"
        elif _PLAIN_KEY.fullmatch(segment):
            path += f".{segment}"
        elif "'" not in segment:
            path += f"['{segment}']"
        elif '"' not in segment:
            path += f'["{segment}"]'
        else:
            return None
    return self.func("VARIANT_GET", base, exp.Literal.string(path), exp.Literal.string(type_))


def _array_element(key: Segment) -> str:
    text = str(key)
    if not text or text.upper() == "NULL" or re.search(r'[\s{},"\\]', text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def _postgres_node(base: exp.Expr, segments: list[Segment], text: bool) -> exp.Expr:
    """``data -> 'a'`` for one segment, ``data #> '{a,b}'`` for a longer path; ``text`` reads ``->>``/``#>>``."""
    if len(segments) == 1:
        extract = exp.JSONExtractScalar if text else exp.JSONExtract
        return extract(this=base.copy(), expression=_json_path(segments), only_json_types=True)

    literal = exp.Literal.string("{" + ",".join(_array_element(s) for s in segments) + "}")
    path_extract = exp.JSONBExtractScalar if text else exp.JSONBExtract
    return path_extract(this=base.copy(), expression=literal)


def postgres_jsonb(self: Generator, base: exp.Expr, segments: list[Segment]) -> str:
    """``jsonb`` and ``json`` navigation; the value stays ``json`` so a later ``->`` still works."""
    return self.sql(_postgres_node(base, segments, text=False))


def postgres_cast(
    self: Generator, base: exp.Expr, segments: list[Segment], to: exp.DataType
) -> str:
    """Read the scalar as text (``->>``), then ``CAST`` unless the type is text.

    ``CAST(data -> 'n' AS INT)`` works on ``jsonb`` only; the text read works on both types.
    """
    node = _postgres_node(base, segments, text=True)
    if to.is_type(*exp.DataType.TEXT_TYPES) and not to.expressions:
        return self.sql(node)
    return self.sql(exp.Cast(this=node, to=to.copy()))


def bigquery_json_value(
    self: Generator, base: exp.Expr, segments: list[Segment], to: exp.DataType | None = None
) -> str:
    """``JSON_VALUE(data, '$.a')``, wrapped in ``CAST`` for a type other than text."""
    node = _bigquery_node(self, base, segments, "JSON_VALUE")
    if to is None or to.is_type(*exp.DataType.TEXT_TYPES):
        return self.sql(node)
    return self.sql(exp.Cast(this=node, to=to.copy()))


def bigquery_json_query(self: Generator, base: exp.Expr, segments: list[Segment]) -> str:
    """``JSON_QUERY(data, '$.a')``, which returns the value as ``JSON``."""
    return self.sql(_bigquery_node(self, base, segments, "JSON_QUERY"))


def _bigquery_node(self: Generator, base: exp.Expr, segments: list[Segment], name: str) -> exp.Expr:
    node: exp.Expr
    if name == "JSON_VALUE":
        node = exp.JSONExtractScalar(
            this=base.copy(), expression=_json_path(segments), scalar_only=True
        )
    else:
        node = exp.JSONExtract(this=base.copy(), expression=_json_path(segments))

    key = self.dialect.ORIGINAL_NAME_META_KEY
    if key:
        node.meta[key] = name
    return node
