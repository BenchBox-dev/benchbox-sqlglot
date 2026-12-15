"""Expression rewrites for engines that reject SQL their peers accept.

Like ``sqlglot.benchbox.rewrites``, every rewrite takes and returns an
expression (``copy=True`` by default) and every gate is an argument, so the
caller picks the read and write dialects and supplies any names the rewrite
must match.
"""

from __future__ import annotations

import re
import typing as t
from collections import Counter
from decimal import Decimal

from sqlglot import exp

E = t.TypeVar("E", bound=exp.Expr)


def clickhouse_statement_timestamp(expression: exp.Expr, copy: bool = True) -> exp.Expr:
    """Render bare current timestamps as statement-constant ClickHouse ``now64(6)``."""

    def rewrite(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.CurrentTimestamp) and all(v is None for v in node.args.values()):
            timestamp = exp.Anonymous(this="now64", expressions=[exp.Literal.number(6)])
            timestamp.add_comments(node.comments)
            return timestamp
        return node

    return expression.transform(rewrite, copy=copy)


def lowercase_identifiers(
    expression: E,
    patterns: t.Iterable[str | t.Pattern[str]],
    copy: bool = True,
) -> E:
    """Lowercase every identifier whose whole name matches one of ``patterns``.

    ClickHouse compares identifiers case-sensitively, so ``D_YEAR`` does not find a
    column created as ``d_year``. Patterns match the exact spelling (case-sensitive,
    anchored at both ends); a quoted identifier is lowercased too. String literals,
    function names and keywords are never touched.

    Args:
        expression: the expression to rewrite.
        patterns: regular expressions (or compiled patterns) for the names to lowercase.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    compiled = [re.compile(p) if isinstance(p, str) else p for p in patterns]
    if copy:
        expression = expression.copy()
    for identifier in expression.find_all(exp.Identifier):
        name = identifier.name
        if name != name.lower() and any(p.fullmatch(name) for p in compiled):
            identifier.set("this", name.lower())
    return expression


_REAL_TYPES = (exp.DType.DOUBLE, exp.DType.FLOAT)


def _branch_slots(node: exp.Expr) -> list[tuple[exp.Expr, str]]:
    if isinstance(node, exp.Case):
        slots = [(branch, "true") for branch in node.args.get("ifs") or []]
        slots.append((node, "default"))
    elif isinstance(node, exp.If) and not isinstance(node.parent, exp.Case):
        slots = [(node, "true"), (node, "false")]
    else:
        return []
    return [(owner, key) for owner, key in slots if owner.args.get(key) is not None]


def _is_real_quotient(node: exp.Expr) -> bool:
    bare = node.unnest()
    if not isinstance(bare, exp.Div):
        return False
    dividend = bare.this.unnest()
    return isinstance(dividend, exp.Cast) and dividend.to.this in _REAL_TYPES


def _has_real_quotient_branch(node: exp.Expr) -> bool:
    return any(_is_real_quotient(owner.args[key]) for owner, key in _branch_slots(node))


def _is_zero_decimal_literal(node: exp.Expr | None) -> bool:
    return (
        isinstance(node, exp.Literal)
        and node.is_number
        and "." in node.name
        and Decimal(node.name) == 0
    )


def _is_zero_decimal_cast(node: exp.Expr | None) -> bool:
    return (
        isinstance(node, exp.Cast)
        and node.to.this == exp.DType.DECIMAL
        and isinstance(node.this, exp.Literal)
        and node.this.is_number
        and Decimal(node.this.name) == 0
    )


def decimal_zero_literals(
    expression: E,
    precision: int = 15,
    scale: int = 2,
    copy: bool = True,
) -> E:
    """Replace a zero decimal literal (``0.0``, ``0.00``) with ``CAST(0 AS DECIMAL(p, s))``.

    A bare ``0.0`` is a ``Float64`` in ClickHouse, so ``COALESCE(decimal_col, 0.0)`` and
    ``CASE WHEN ... THEN 0.0 ELSE decimal_col END`` mix a float with a decimal and either
    fail or lose exactness. The literal is replaced where it is an argument of
    ``COALESCE``, an operand of ``+``, ``-``, ``*`` or ``/`` whose other operand is a
    column, or a ``THEN``/``ELSE`` result.

    A zero that shares its ``CASE``/``IF`` with a quotient whose dividend is already cast to
    ``DOUBLE`` (``decimal_division_to_double``) stays ``0.0``, a ``Float64``, because ClickHouse
    has no common type for ``Float64`` and ``Decimal`` without the Variant type.

    Args:
        expression: the expression to rewrite.
        precision: precision of the decimal type.
        scale: scale of the decimal type.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()

    def zero() -> exp.Cast:
        return exp.cast(
            exp.Literal.number(0),
            exp.DataType.build(
                exp.DType.DECIMAL,
                expressions=[
                    exp.DataTypeParam(this=exp.Literal.number(precision)),
                    exp.DataTypeParam(this=exp.Literal.number(scale)),
                ],
                nullable=False,
            ),
        )

    for coalesce in list(expression.find_all(exp.Coalesce)):
        if _is_zero_decimal_literal(coalesce.this):
            coalesce.set("this", zero())
        coalesce.set(
            "expressions",
            [zero() if _is_zero_decimal_literal(item) else item for item in coalesce.expressions],
        )
    for binary in list(expression.find_all(exp.Add, exp.Sub, exp.Mul, exp.Div)):
        left, right = binary.this, binary.expression
        if _is_zero_decimal_literal(right) and isinstance(left, exp.Column):
            binary.set("expression", zero())
        elif _is_zero_decimal_literal(left) and isinstance(right, exp.Column):
            binary.set("this", zero())
    for branch in list(expression.find_all(exp.If)):
        if _has_real_quotient_branch(
            branch.parent if isinstance(branch.parent, exp.Case) else branch
        ):
            continue
        if _is_zero_decimal_literal(branch.args.get("true")):
            branch.set("true", zero())
        if _is_zero_decimal_literal(branch.args.get("false")):
            branch.set("false", zero())
    for case in list(expression.find_all(exp.Case)):
        if _has_real_quotient_branch(case):
            continue
        if _is_zero_decimal_literal(case.args.get("default")):
            case.set("default", zero())
    return expression


def _last_select(expression: exp.Expr) -> exp.Select | None:
    while isinstance(expression, exp.SetOperation):
        expression = expression.expression
    return expression if isinstance(expression, exp.Select) else None


def add_query_settings(
    expression: E,
    settings: t.Mapping[str, str | int | float | bool],
    copy: bool = True,
) -> E:
    """Append ``SETTINGS name = value, ...`` to a top-level ClickHouse query.

    Applies to a ``SELECT`` (including one with a ``WITH``) and to the last ``SELECT`` of a
    ``UNION``/``INTERSECT``/``EXCEPT``, where ClickHouse reads it as the setting of the whole
    query. A setting the query already carries is replaced, not repeated. Any other
    expression (DDL, inserts, parenthesized queries) is returned unchanged.

    Args:
        expression: the expression to rewrite.
        settings: setting names mapped to values; strings become string literals and booleans
            become ``1`` or ``0``.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    select = _last_select(expression)
    if select is None or not settings:
        return expression

    def literal(value: str | int | float | bool) -> exp.Expr:
        if isinstance(value, str):
            return exp.Literal.string(value)
        return exp.Literal.number(int(value) if isinstance(value, bool) else value)

    new = {
        name.lower(): exp.EQ(this=exp.var(name), expression=literal(v))
        for name, v in settings.items()
    }
    kept = [
        item
        for item in select.args.get("settings") or []
        if not (isinstance(item, exp.EQ) and item.this.name.lower() in new)
    ]
    select.set("settings", [*kept, *new.values()])
    return expression


def _conjuncts(node: exp.Expr) -> list[exp.Expr]:
    node = node.unnest()
    if isinstance(node, exp.And):
        return [*_conjuncts(node.this), *_conjuncts(node.expression)]
    return [node]


def _source_names(select: exp.Select) -> set[str]:
    names: set[str] = set()
    sources = [select.args["from_"].this] if select.args.get("from_") else []
    sources.extend(join.this for join in select.args.get("joins") or [])
    for source in sources:
        if source.alias_or_name:
            names.add(source.alias_or_name.lower())
    return names


def _outer_references(node: exp.Expr, inner: set[str]) -> list[exp.Column]:
    return [
        column
        for column in node.find_all(exp.Column)
        if column.table and column.table.lower() not in inner
    ]


def _is_positive_filter(node: exp.Expr) -> bool:
    parent = node.parent
    while isinstance(parent, (exp.And, exp.Or, exp.Paren)):
        parent = parent.parent
    return isinstance(parent, exp.Where)


def correlated_exists_to_in(
    expression: E,
    expected: int | None = None,
    copy: bool = True,
) -> E:
    """Turn ``EXISTS (SELECT ... WHERE outer.k = inner.k AND ...)`` into ``outer.k IN (SELECT inner.k ...)``.

    ClickHouse cannot plan a correlated ``EXISTS`` that is combined with ``OR``; the ``IN``
    form is a semi-join it can. An ``EXISTS`` is rewritten when it sits in a ``WHERE``
    under ``AND``/``OR`` only (a ``NOT`` anywhere above it would turn ``NULL`` into a
    different result), is a plain ``SELECT`` with a ``WHERE`` (no ``DISTINCT``, ``GROUP BY``,
    ``HAVING``, window, ``LIMIT``, aggregate or set operation), and has exactly one
    correlated predicate: an equality between a qualified column of an outer source and an
    expression of the inner sources. All other references must be to inner sources. Outer
    columns are recognized by a qualifier that names no inner source.

    Args:
        expression: the expression to rewrite.
        expected: when given, the number of rewrites required; a different count raises
            ``ValueError`` so a query of an unexpected shape fails closed instead of running
            in a form the engine cannot plan.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    count = 0
    for node in reversed(list(expression.find_all(exp.Exists, bfs=False))):
        inner = node.this
        if not isinstance(inner, exp.Select) or not _is_positive_filter(node):
            continue
        if (
            any(
                inner.args.get(k)
                for k in ("distinct", "group", "having", "qualify", "limit", "offset", "windows")
            )
            or not inner.args.get("where")
            or inner.find(exp.AggFunc, exp.Window)
        ):
            continue
        names = _source_names(inner)
        conjuncts = _conjuncts(inner.args["where"].this)
        correlated = [c for c in conjuncts if _outer_references(c, names)]
        if len(correlated) != 1:
            continue
        predicate = correlated[0]
        if not isinstance(predicate, exp.EQ):
            continue
        sides = [predicate.this, predicate.expression]
        outer_sides = [
            s for s in sides if isinstance(s, exp.Column) and _outer_references(s, names)
        ]
        inner_sides = [s for s in sides if not _outer_references(s, names)]
        if len(outer_sides) != 1 or len(inner_sides) != 1:
            continue
        other = [c for c in inner.args.get("joins") or []] + [e for e in inner.expressions]
        if any(_outer_references(o, names) for o in other):
            continue
        rest = [c for c in conjuncts if c is not predicate]
        inner.set("expressions", [inner_sides[0].copy()])
        if rest:
            inner.set("where", exp.Where(this=exp.and_(*[c.copy() for c in rest], copy=False)))
        else:
            inner.set("where", None)
        node.replace(exp.In(this=outer_sides[0].copy(), query=exp.Subquery(this=inner.copy())))
        count += 1
    if expected is not None and count != expected:
        raise ValueError(f"expected {expected} correlated EXISTS rewrites, applied {count}")
    return expression


def add_derived_table_aliases(
    expression: E,
    prefix: str = "_sq",
    quoted: bool = True,
    copy: bool = True,
) -> E:
    """Give every unaliased derived table in ``FROM`` or a join an alias ``<prefix><n>``.

    StarRocks and Doris require every derived table to have an alias. Numbering starts at
    ``0`` and follows the order the tables appear in the text, outer queries first. Tables
    that already have an alias, ``IN``/``EXISTS`` subqueries and scalar subqueries are left
    alone.

    Args:
        expression: the expression to rewrite.
        prefix: alias prefix.
        quoted: quote the generated alias.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    number = 0
    for node in expression.walk(bfs=False):
        if (
            isinstance(node, exp.Subquery)
            and isinstance(node.parent, (exp.From, exp.Join))
            and node.parent.this is node
            and not node.alias
            and isinstance(node.this, (exp.Query, exp.With))
        ):
            node.set(
                "alias",
                exp.TableAlias(this=exp.to_identifier(f"{prefix}{number}", quoted=quoted)),
            )
            number += 1
    return expression


def qualify_order_by_columns(
    expression: E,
    qualifiers: t.Mapping[str, str],
    copy: bool = True,
) -> E:
    """Qualify unqualified ``ORDER BY`` columns with the source that ``qualifiers`` names.

    When several sources of a query expose a column of the same name (``item_id`` in three
    CTEs joined together), an unqualified ``ORDER BY item_id`` is ambiguous on engines that
    resolve it against the sources rather than the select list. For each ``SELECT`` whose
    ``FROM``/``JOIN`` sources include the table ``qualifiers[column]``, an unqualified
    ``ORDER BY`` reference to ``column`` becomes ``table.column``. A reference is left alone
    when a select-list alias of the same name defines something other than that column.

    Args:
        expression: the expression to rewrite.
        qualifiers: column name mapped to the source (table, CTE or alias) to qualify it with;
            names compare case-insensitively.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    wanted = {column.lower(): table for column, table in qualifiers.items()}
    for select in expression.find_all(exp.Select):
        order = select.args.get("order")
        if not order or not wanted:
            continue
        sources = _source_names(select)
        redefined = {
            item.alias.lower()
            for item in select.expressions
            if isinstance(item, exp.Alias)
            and not (
                isinstance(item.this, exp.Column) and item.this.name.lower() == item.alias.lower()
            )
        }
        for column in order.find_all(exp.Column):
            table = wanted.get(column.name.lower())
            if (
                column.table
                or table is None
                or table.lower() not in sources
                or column.name.lower() in redefined
            ):
                continue
            column.set("table", exp.to_identifier(table, quoted=column.this.args.get("quoted")))
    return expression


def alias_qualified_projections(expression: E, top_level: bool = False, copy: bool = True) -> E:
    """Name every qualified column projected by a nested ``SELECT`` after the column.

    ClickHouse can name the output of ``SELECT v1.d_year FROM v1, v1 AS v1_lag`` ``v1.d_year`` when the
    same table appears more than once in the ``FROM`` clause, so an outer ``WHERE d_year = 2001`` fails
    with an unknown identifier. SQL names the column ``d_year``. The rewrite writes ``v1.d_year AS
    d_year`` in every ``SELECT`` that sits in a ``WITH`` or a subquery. A projection is left alone when
    the name would repeat another output name of the same ``SELECT`` (the engine then keeps the
    qualified names apart) and ``*`` projections are never touched.

    Args:
        expression: the expression to rewrite.
        top_level: also alias the projections of the outermost query, which only changes the result
            column names a client reads.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for select in list(expression.find_all(exp.Select)):
        if not top_level and select.find_ancestor(exp.CTE, exp.Subquery) is None:
            continue
        names = [projection.unnest().alias_or_name.lower() for projection in select.expressions]
        for projection in list(select.expressions):
            column = projection.unnest()
            if (
                isinstance(column, exp.Column)
                and column.table
                and not isinstance(column.this, exp.Star)
                and names.count(column.name.lower()) == 1
            ):
                projection.replace(exp.Alias(this=column.copy(), alias=column.this.copy()))
    return expression


def _query_output_names(query: exp.Expr) -> set[str] | None:
    """Return the lowercase output names of a query, or ``None`` when a ``*`` hides them."""
    node = query
    while isinstance(node, (exp.Subquery, exp.SetOperation)):
        node = node.this
    if not isinstance(node, exp.Select):
        return None
    names: set[str] = set()
    for projection in node.expressions:
        if isinstance(projection, exp.Star) or (
            isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
        ):
            return None
        names.add(projection.alias_or_name.lower())
    return names


def _derived_sources(select: exp.Select) -> dict[str, tuple[exp.Identifier, set[str]]] | None:
    """Map each ``FROM``/``JOIN`` source of ``select`` to its alias and output names.

    Only derived tables and references to a ``WITH`` entry have output names that can be read
    from the query, so any other source (a base table, a table function) makes the result ``None``.
    """
    ctes: dict[str, exp.Expr] = {}
    ancestor: exp.Expr | None = select
    while ancestor is not None:
        clause = ancestor.args.get("with_")
        if clause is not None:
            for cte in clause.expressions:
                ctes.setdefault(cte.alias.lower(), cte.this)
        ancestor = ancestor.parent
    sources = [select.args["from_"].this] if select.args.get("from_") else []
    sources.extend(join.this for join in select.args.get("joins") or [])
    found: dict[str, tuple[exp.Identifier, set[str]]] = {}
    for source in sources:
        alias = source.args.get("alias")
        if isinstance(source, exp.Subquery) and alias is not None:
            names = _query_output_names(source.this)
        elif isinstance(source, exp.Table) and not source.db and source.name.lower() in ctes:
            names = _query_output_names(ctes[source.name.lower()])
        else:
            return None
        if names is None:
            return None
        found[source.alias_or_name.lower()] = (
            alias.this.copy() if alias is not None else source.this.copy(),
            names,
        )
    return found


def qualify_alias_shadowed_columns(expression: E, copy: bool = True) -> E:
    """Qualify a column that a projection alias of the same name hides, outside ``ORDER BY``.

    ClickHouse resolves a name to a projection alias before a column of the same name, so
    ``SELECT SUM(jan_sales) AS jan_sales, SUM(jan_sales / sq_ft) AS jan_per_sq_foot FROM (...) AS x``
    reads the second ``jan_sales`` as the first aggregate and fails with ``ILLEGAL_AGGREGATION``; in a
    ``WHERE`` or ``GROUP BY`` the alias can silently replace the column. SQL resolves those clauses
    against the ``FROM`` sources, and the rewrite writes that reading out: ``SUM(x.jan_sales / sq_ft)``.

    A column is qualified only when its nearest ``SELECT`` projects an alias of that name (other than
    the same column under its own name), every ``FROM`` and ``JOIN`` source is a derived table or a
    ``WITH`` entry with a readable output list, and exactly one source outputs that name. ``ORDER BY``
    keeps the alias, as SQL does, and a ``SELECT`` with any other source is left alone because its
    columns are unknown.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for select in list(expression.find_all(exp.Select)):
        aliases = {
            projection.alias.lower()
            for projection in select.expressions
            if isinstance(projection, exp.Alias)
            and not (
                isinstance(projection.this, exp.Column)
                and projection.this.name.lower() == projection.alias.lower()
            )
        }
        if not aliases:
            continue
        sources = _derived_sources(select)
        if not sources:
            continue
        for column in list(select.find_all(exp.Column)):
            name = column.name.lower()
            if column.table or name not in aliases:
                continue
            if column.find_ancestor(exp.Select) is not select or column.find_ancestor(exp.Order):
                continue
            owners = [alias for alias, names in sources.values() if name in names]
            if len(owners) == 1:
                column.set("table", owners[0].copy())
    return expression


def decimal_division_to_double(expression: E, copy: bool = True) -> E:
    """Divide as ``DOUBLE`` so ClickHouse keeps the fractional digits of a decimal quotient.

    ClickHouse gives ``Decimal(p, s) / Decimal`` and ``Decimal(p, s) / Int`` the scale ``s`` of the
    dividend and truncates the rest (``CAST(75 AS Decimal(9, 2)) / 7`` is ``10.71``, not
    ``10.714285714285714``), where DuckDB, SQLite and DataFusion divide in double precision.
    The rewrite casts the dividend of every ``/`` to ``DOUBLE`` (``CAST(x AS Nullable(Float64))`` on
    ClickHouse, which keeps NULL), so the quotient is ``Float64`` whatever the operand types are.
    Integer quotients are already ``Float64`` in ClickHouse and do not change. A dividend that is
    already ``DOUBLE``/``FLOAT``, a literal with a decimal point or exponent (ClickHouse reads it as
    ``Float64``) or another division is left alone, so applying the rewrite twice changes nothing.

    A zero divisor then yields ``inf`` (as in DuckDB) instead of ClickHouse's decimal division error;
    combine with ``safe_division`` or ``nullif_zero_divisors`` for NULL.

    ClickHouse has no common type for ``Float64`` and ``Decimal`` unless the experimental Variant
    type is enabled, so a ``CASE``/``IF`` that returns a quotient in one branch and a
    ``CAST(0 AS DECIMAL(p, s))`` zero (what ``decimal_zero_literals`` writes) in another gets
    ``CAST(0 AS DOUBLE)`` for that zero (TPC-DS Q11). Other branch types are left alone.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for node in expression.find_all(exp.Div):
        dividend = node.this
        bare = dividend.unnest()
        if isinstance(bare, exp.Div):
            continue
        if isinstance(bare, exp.Literal) and bare.is_number and any(c in bare.name for c in ".eE"):
            continue
        if isinstance(bare, exp.Cast) and bare.to.this in _REAL_TYPES:
            continue
        node.set("this", exp.Cast(this=dividend, to=exp.DataType.build(exp.DType.DOUBLE)))
    for branching in list(expression.find_all(exp.Case, exp.If)):
        if not _has_real_quotient_branch(branching):
            continue
        for owner, key in _branch_slots(branching):
            if _is_zero_decimal_cast(owner.args[key]):
                owner.set(
                    key,
                    exp.Cast(this=exp.Literal.number(0), to=exp.DataType.build(exp.DType.DOUBLE)),
                )
    return expression


def _decimal_scale(data_type: exp.DataType) -> int | None:
    params = data_type.expressions
    if data_type.this != exp.DType.DECIMAL or len(params) != 2:
        return None
    values = [p.this for p in params if isinstance(p, exp.DataTypeParam)]
    if len(values) != 2 or not all(isinstance(v, exp.Literal) and v.is_int for v in values):
        return None
    return int(values[1].name)


def _scaled_integer(operand: exp.Expr, operand_scale: int, integer_type: exp.DataType) -> exp.Expr:
    if not isinstance(operand, (exp.Literal, exp.Column, exp.Paren, exp.Func)):
        operand = exp.paren(operand, copy=False)
    scaled = exp.Mul(this=operand, expression=exp.Literal.number(10**operand_scale))
    return exp.Cast(this=scaled, to=integer_type.copy())


def exact_decimal_quotients(
    expression: E,
    operand_scale: int = 6,
    copy: bool = True,
    *,
    decimal_scaled_integers: bool = False,
) -> E:
    """Make ``CAST(x / y AS DECIMAL(p, s))`` exact on engines that divide decimals in ``DOUBLE``.

    DuckDB computes ``DECIMAL / DECIMAL`` as ``DOUBLE`` at any width, so
    ``CAST(1.71 / 6.00 AS DECIMAL(10, 2))`` is ``0.28`` (the double is ``0.28499999...``), not
    ``0.29``, which is the exact quotient rounded half away from zero. The rewrite divides scaled
    integers instead. With ``X = CAST(x * 10^operand_scale AS HUGEINT)`` and ``Y`` likewise, the
    quotient rounded half away from zero at scale ``s`` is
    ``q = (2 * ABS(X) * 10^s + ABS(Y)) // (2 * ABS(Y))`` with the sign of ``X / Y`` restored
    (``-1`` when exactly one of ``X`` and ``Y`` is negative), and the result is
    ``CAST(CAST(sign * q AS DECIMAL(38, 0)) * CAST(10^-s AS DECIMAL(s, s)) AS DECIMAL(p, s))``,
    which stays exact (``DECIMAL(38, 0) * DECIMAL(s, s)`` is ``DECIMAL(38, s)``). A scale of
    ``0`` casts ``sign * q`` directly.

    Only a ``CAST`` to ``DECIMAL`` with an explicit precision and scale whose operand (through
    parentheses) is a ``/`` is rewritten. A bare ``/`` and a cast to another type are left alone,
    and the rewritten cast no longer holds a ``/``, so applying the rewrite twice changes nothing.

    A NULL operand gives NULL, and so does a zero divisor: a divisor that is literally zero, or
    smaller than ``10^-operand_scale`` so that ``Y`` is ``0``, divides by ``NULLIF(ABS(Y), 0)``.
    Engines disagree on integer division by zero (DuckDB 2.0 raises, earlier releases give NULL),
    so the guard gives every engine NULL. Operands are exact to ``operand_scale`` decimals and,
    scaled, must fit ``HUGEINT``.

    Args:
        expression: the expression to rewrite.
        operand_scale: decimals of each operand that take part in the division.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    integer_type = exp.DataType.build("DECIMAL(38, 0)" if decimal_scaled_integers else "INT128")
    casts = [
        node
        for node in expression.find_all(exp.Cast)
        if _decimal_scale(node.to) is not None and isinstance(node.this.unnest(), exp.Div)
    ]
    # Children first, so a division inside an operand is rewritten before its parent copies it.
    for node in reversed(casts):
        scale = t.cast(int, _decimal_scale(node.to))
        quotient = node.this.unnest()
        dividend = _scaled_integer(quotient.this, operand_scale, integer_type)
        divisor = _scaled_integer(quotient.expression, operand_scale, integer_type)

        def zero_below(operand: exp.Expr) -> exp.Expr:
            return exp.paren(exp.LT(this=operand.copy(), expression=exp.Literal.number(0)))

        sign = exp.Case(
            ifs=[
                exp.If(
                    this=exp.NEQ(this=zero_below(dividend), expression=zero_below(divisor)),
                    true=exp.Neg(this=exp.Literal.number(1)),
                )
            ],
            default=exp.Literal.number(1),
        )
        numerator = exp.Add(
            this=exp.Mul(
                this=exp.Mul(this=exp.Literal.number(2), expression=exp.Abs(this=dividend.copy())),
                expression=exp.Literal.number(10**scale),
            ),
            expression=exp.Abs(this=divisor.copy()),
        )
        denominator = exp.paren(
            exp.Mul(
                this=exp.Literal.number(2),
                expression=exp.Nullif(
                    this=exp.Abs(this=divisor.copy()), expression=exp.Literal.number(0)
                ),
            )
        )
        rounded: exp.Expr
        if decimal_scaled_integers:
            remainder = exp.Mod(this=exp.paren(numerator.copy()), expression=denominator.copy())
            multiple = exp.Sub(this=exp.paren(numerator), expression=exp.paren(remainder))
            wide_integer = exp.DataType.build("DECIMAL(76, 0)")
            rounded = exp.Div(
                this=exp.Cast(this=multiple, to=wide_integer.copy()),
                expression=exp.Cast(this=denominator, to=wide_integer),
                typed=True,
            )
        else:
            rounded = exp.IntDiv(this=exp.paren(numerator), expression=denominator)
        signed = exp.Mul(this=exp.paren(sign), expression=exp.paren(rounded))
        result: exp.Expr = exp.Cast(
            this=signed, to=exp.DataType.build("DECIMAL(38, 0)", dialect="duckdb")
        )
        if scale:
            unit = exp.Cast(
                this=exp.Literal.number("0." + "0" * (scale - 1) + "1"),
                to=exp.DataType.build(f"DECIMAL({scale}, {scale})", dialect="duckdb"),
            )
            result = exp.Mul(this=result, expression=unit)
        node.set("this", result)
    return expression


def use_nulls_for_rollups(expression: E, copy: bool = True) -> E:
    """Add ``SETTINGS group_by_use_nulls = 1`` to a ClickHouse query that has ``ROLLUP``, ``CUBE`` or ``GROUPING SETS``.

    ClickHouse fills a rolled-up key with the default value of its type (``''`` for a string, ``0`` for
    a number) unless the key column is ``Nullable``, so the grand-total row of
    ``GROUP BY ROLLUP (channel, id)`` over literal branches (TPC-DS Q5, Q14, Q77, Q80) carries ``''``
    and ``0`` where SQL, and every other engine, has NULL. The setting makes ClickHouse write NULL.
    Queries without a rollup, cube or grouping set are returned unchanged.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if expression.find(exp.Rollup, exp.Cube, exp.GroupingSets) is None:
        return expression
    return add_query_settings(expression, {"group_by_use_nulls": 1}, copy=False)


_NUMERIC_OPERANDS = (exp.Sum, exp.Count, exp.Avg, exp.Add, exp.Sub, exp.Mul, exp.Div)


def _comparison_operand(node: exp.Expr) -> exp.Expr:
    """Strip parentheses and a scalar subquery of one value; a ``MIN``/``MAX`` stays."""
    node = node.unnest()
    select = node.this if isinstance(node, exp.Subquery) else node
    if isinstance(select, exp.Select) and len(select.expressions) == 1:
        node = select.expressions[0]
        node = node.this if isinstance(node, exp.Alias) else node
    return node.unnest()


def _is_numeric_operand(node: exp.Expr) -> bool:
    node = _comparison_operand(node)
    if isinstance(node, (exp.Max, exp.Min)):
        node = node.this.unnest()
    if isinstance(node, exp.Literal):
        return not node.is_string
    if isinstance(node, exp.Cast):
        return node.to.is_type(*exp.DataType.NUMERIC_TYPES)
    return isinstance(node, _NUMERIC_OPERANDS)


def cast_compared_columns(expression: E, columns: t.Mapping[str, str], copy: bool = True) -> E:
    """Cast named text columns that a comparison reads against a number.

    DuckDB compares ``VARCHAR = BIGINT`` by casting the text to the number (``messageData = SUM(Value)``);
    ClickHouse has no common type for ``String`` and ``Int64`` and fails. For each comparison
    (``=``, ``<>``, ``<``, ``<=``, ``>``, ``>=``) with a named column on one side, directly, as the
    single value of a scalar subquery or as the argument of ``MIN``/``MAX`` there, and a number on the
    other (a numeric literal, a numeric ``CAST``, ``SUM``, ``COUNT``, ``AVG`` or arithmetic, also as the
    value of a scalar subquery), the column is wrapped in ``CAST(col AS <type>)``. Under ``MIN``/``MAX``
    the aggregate is cast, not its argument: DuckDB takes the text's minimum or maximum first
    (``'9'`` > ``'10'``) and casts that. The cast is the one DuckDB performs, so a value that is not a
    number fails there too. Other uses of the column are untouched.

    Args:
        expression: the expression to rewrite.
        columns: column name (case-insensitive, qualifier ignored) to the type to cast to.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    types = {name.lower(): exp.DataType.build(type_) for name, type_ in columns.items()}
    if copy:
        expression = expression.copy()
    for comparison in list(expression.find_all(exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        for mine, other in (
            (comparison.this, comparison.expression),
            (comparison.expression, comparison.this),
        ):
            operand = _comparison_operand(mine)
            column = operand.this.unnest() if isinstance(operand, (exp.Max, exp.Min)) else operand
            if (
                isinstance(column, exp.Column)
                and column.name.lower() in types
                and _is_numeric_operand(other)
            ):
                # The aggregate is cast, not its argument: DuckDB takes MIN/MAX of the text first.
                operand.replace(exp.Cast(this=operand.copy(), to=types[column.name.lower()].copy()))
                break
    return expression


def type_placeholders(
    expression: E,
    types: t.Mapping[str, str],
    default: str | None = None,
    copy: bool = True,
) -> E:
    """Give every named placeholder the ClickHouse type its ``{name:Type}`` form needs.

    ClickHouse query parameters carry a type (``{batch_id:Int32}``); a placeholder parsed from
    ``$batch_id`` has none, and the generator writes ``{batch_id: }``. Placeholders already typed are
    left alone.

    Args:
        expression: the expression to rewrite.
        types: placeholder name to type, in any dialect's spelling of a column type (``INT``, ``DATE``).
        default: the type of a placeholder that ``types`` does not name; such a placeholder raises
            ``ValueError`` when this is ``None``.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for placeholder in expression.find_all(exp.Placeholder):
        if placeholder.args.get("kind") or not placeholder.this or placeholder.args.get("jdbc"):
            continue
        type_ = types.get(placeholder.name, default)
        if type_ is None:
            raise ValueError(f"No type for placeholder {placeholder.name!r}")
        kind = exp.DataType.build(type_)
        kind.set("nullable", False)
        placeholder.set("kind", kind)
    return expression


def wide_date_types(expression: E, copy: bool = True) -> E:
    """Cast to ``Date32`` and ``DateTime64(6)`` where a cast names ``DATE`` or ``TIMESTAMP``.

    ClickHouse ``Date`` covers 1970-01-01 to 2149-06-06 and ``DateTime`` 1970 to 2106 with whole seconds:
    ``CAST('1800-01-01' AS Date)`` is silently 1970-01-01 and ``CAST('9999-12-31' AS Date)`` is
    2149-06-06. ``Date32`` and ``DateTime64(6)`` keep the values DuckDB keeps (a microsecond
    ``TIMESTAMP``): both hold 1800-01-01 and 9999-12-31 on ClickHouse 26.11 (older releases limit
    ``Date32`` to 1900-2299 and clamp silently, so check the range on the target version). Every
    ``CAST``/``TRY_CAST`` and typed literal (``DATE '1800-01-01'`` parses as a cast) to ``DATE`` or
    ``TIMESTAMP`` is rewritten; columns declared in DDL are a type-map matter for the caller.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for cast in list(expression.find_all(exp.Cast, exp.TryCast)):
        target = cast.args.get("to")
        if not isinstance(target, exp.DataType) or target.expressions:
            continue
        if target.is_type(exp.DType.DATE):
            wide = exp.DataType.build("Date32", dialect="clickhouse")
        elif target.is_type(exp.DType.TIMESTAMP, exp.DType.TIMESTAMPNTZ):
            wide = exp.DataType.build("DateTime64(6)", dialect="clickhouse")
        else:
            continue
        wide.set("nullable", True)
        cast.set("to", wide)
    return expression


_FRAME_AGGREGATES = (exp.Max, exp.Min, exp.Sum, exp.Count, exp.Avg, exp.ArgMax, exp.ArgMin)
_INTERVAL_PART = re.compile(r"\s*([+-]?\d+)\s*(year|month|week|day)s?\s*", re.IGNORECASE)


def _interval_parts(text: str) -> tuple[int, int] | None:
    """``'1 year -1 day'`` as (months, days), or ``None`` when the text is anything else."""
    months = days = position = 0
    if not text.strip():
        return None
    while position < len(text):
        match = _INTERVAL_PART.match(text, position)
        if match is None:
            return None
        amount, unit = int(match.group(1)), match.group(2).lower()
        months += amount * (12 if unit == "year" else 1) if unit in ("year", "month") else 0
        days += amount * (7 if unit == "week" else 1) if unit in ("week", "day") else 0
        position = match.end()
    return months, days


def _frame_start(offset: exp.Expr, key: exp.Expr) -> exp.Expr | None:
    """``key - offset`` the way DuckDB computes the start of a ``RANGE`` frame, or ``None``."""
    if isinstance(offset, exp.Literal) and not offset.is_string:
        return exp.Sub(this=key.copy(), expression=offset.copy())
    if not isinstance(offset, exp.Interval) or not isinstance(offset.this, exp.Literal):
        return None
    if offset.args.get("unit") is not None:
        text = f"{offset.this.name} {offset.args['unit'].name}"
    else:
        text = offset.this.name
    parts = _interval_parts(text)
    if parts is None:
        return None
    months, days = parts
    start = key.copy()
    # months first (clamped at the end of a month), then days, as DuckDB subtracts an interval
    for amount, units in ((months, ("YEAR", "MONTH")), (days, ("DAY",))):
        if not amount:
            continue
        unit = units[0] if len(units) == 2 and amount % 12 == 0 else units[-1]
        count = abs(amount) // 12 if unit == "YEAR" else abs(amount)
        interval = exp.Interval(this=exp.Literal.number(count), unit=exp.var(unit))
        start = (exp.Sub if amount > 0 else exp.Add)(this=start, expression=interval)
    return start


def range_windows_to_self_join(
    expression: E, copy: bool = True, partition_null_safe: bool = True
) -> E:
    """Rewrite ``RANGE BETWEEN <offset> PRECEDING AND CURRENT ROW`` windows as a self-join with ``GROUP BY``.

    ClickHouse accepts only constant numeric offsets in a ``RANGE`` frame, so a frame measured in
    calendar time (``INTERVAL '1 year -1 day' PRECEDING``, 365 or 366 days) cannot run there; a
    ``RANGE`` frame is not available for ``ARG_MAX``/``ARG_MIN`` windows on PostgreSQL either. A
    ``SELECT`` over one table or CTE whose every window function is an ``AVG``, ``COUNT``, ``MAX``,
    ``MIN``, ``SUM``, ``ARG_MAX`` or ``ARG_MIN`` over the same ``PARTITION BY ... ORDER BY key RANGE``
    frame becomes::

        WITH __w0 AS (SELECT *, ROW_NUMBER() OVER () AS __rid FROM <source> WHERE <where>)
        SELECT <plain items over cur>, <aggregates over prev>
        FROM __w0 AS cur JOIN __w0 AS prev
          ON prev.<partition> IS NOT DISTINCT FROM cur.<partition>
         AND prev.<key> <= cur.<key> AND prev.<key> >= <cur.key minus the offset>
        GROUP BY cur.__rid, <plain items>

    The frame of a row is the rows of its partition whose key lies in ``[key - offset, key]``, peers
    included, which is what the join selects; the row itself always matches, so the inner join keeps
    every row, and ``__rid`` makes duplicate rows distinct groups. The start of an interval frame is
    computed as DuckDB does: months first (a 29 February start clamps to 28 February), then days, so
    ``INTERVAL '1 year -1 day'`` is ``key - INTERVAL 1 YEAR + INTERVAL 1 DAY``.

    The key and the partition columns must not be NULL where the window runs (a NULL key has only
    NULL peers in a window, and a NULL never satisfies ``<=``). A ``SELECT`` that has joins, ``GROUP BY``,
    ``HAVING``, ``DISTINCT``, ``ORDER BY``, ``LIMIT``, ``QUALIFY``, a window function in another clause,
    a different window, another frame or a function outside the list is left alone, as is one whose
    columns are qualified by anything but its single source. Window items must be aggregates (not
    mixed with other columns).

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.
        partition_null_safe: match the ``PARTITION BY`` columns with ``IS NOT DISTINCT FROM``. ``False``
            writes ``=``, which engines such as PostgreSQL can hash or merge join; the result is the same
            when the partition columns are never ``NULL``. The ``ORDER BY`` key is not affected.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    counter = 0
    for select in list(expression.find_all(exp.Select)):
        if _rewrite_range_select(select, f"__w{counter}", partition_null_safe):
            counter += 1
    return expression


def _rewrite_range_select(
    select: exp.Select, cte_name: str, partition_null_safe: bool = True
) -> bool:
    from_ = select.args.get("from_")
    if (
        from_ is None
        or select.args.get("joins")
        or any(
            select.args.get(key)
            for key in ("group", "having", "distinct", "order", "limit", "qualify", "offset")
        )
    ):
        return False
    windows = {
        w.this.name.lower(): w
        for w in select.args.get("windows") or []
        if isinstance(w.this, exp.Identifier)
    }
    in_items = [w for item in select.expressions for w in item.find_all(exp.Window)]
    if not in_items:
        return False
    allowed = {id(w) for w in in_items} | {id(w) for w in windows.values()}
    if any(
        id(w) not in allowed
        for w in select.find_all(exp.Window)
        if w.find_ancestor(exp.Select) is select
    ):
        return False

    spec_of = None
    for window in in_items:
        definition = (
            windows.get(window.args["alias"].name.lower()) if window.args.get("alias") else window
        )
        if definition is None or not isinstance(window.this, _FRAME_AGGREGATES):
            return False
        signature = (
            tuple(p.sql() for p in definition.args.get("partition_by") or []),
            definition.args["order"].sql() if definition.args.get("order") else None,
            definition.args["spec"].sql() if definition.args.get("spec") else None,
        )
        if spec_of is None:
            spec_of = (definition, signature)
        elif spec_of[1] != signature:
            return False
    assert spec_of is not None
    definition = spec_of[0]
    order = definition.args.get("order")
    spec = definition.args.get("spec")
    if (
        order is None
        or len(order.expressions) != 1
        or order.expressions[0].args.get("desc")
        or spec is None
        or spec.args.get("kind") != "RANGE"
        or spec.args.get("start_side") != "PRECEDING"
        or str(spec.args.get("end")).upper() != "CURRENT ROW"
        or spec.args.get("end_side")
        or definition.args.get("alias")
    ):
        return False

    source_alias = from_.this.alias_or_name.lower()

    def qualify(node: exp.Expr, side: str) -> exp.Expr | None:
        node = node.copy()
        holder = exp.Paren(this=node)
        for column in list(holder.find_all(exp.Column)):
            if column.table and column.table.lower() != source_alias:
                return None
            column.set("table", exp.to_identifier(side))
        return holder.this

    key = order.expressions[0].this
    cur_key, prev_key = qualify(key, "cur"), qualify(key, "prev")
    start = _frame_start(spec.args["start"], cur_key) if cur_key is not None else None
    if cur_key is None or prev_key is None or start is None:
        return False
    conditions: list[exp.Expr] = []
    for part in definition.args.get("partition_by") or []:
        cur_part, prev_part = qualify(part, "cur"), qualify(part, "prev")
        if cur_part is None or prev_part is None:
            return False
        conditions.append(
            exp.Paren(this=exp.NullSafeEQ(this=prev_part, expression=cur_part))
            if partition_null_safe
            else exp.EQ(this=prev_part, expression=cur_part)
        )
    conditions.append(exp.LTE(this=prev_key.copy(), expression=cur_key.copy()))
    conditions.append(exp.GTE(this=prev_key.copy(), expression=start))

    items: list[exp.Expr] = []
    group: list[exp.Expr] = [exp.column("__rid", table="cur")]
    for item in select.expressions:
        if isinstance(item, exp.Star) or (
            isinstance(item, exp.Column) and isinstance(item.this, exp.Star)
        ):
            return False
        name = item.alias_or_name
        body = item.this if isinstance(item, exp.Alias) else item
        if body.find(exp.Window):
            rewritten = body.copy()
            for window in list(rewritten.find_all(exp.Window)):
                aggregate = qualify(window.this, "prev")
                if aggregate is None:
                    return False
                if window is rewritten:
                    rewritten = aggregate
                else:
                    window.replace(aggregate)
            if any(
                not column.find_ancestor(exp.AggFunc) for column in rewritten.find_all(exp.Column)
            ):
                return False
            items.append(exp.alias_(rewritten, name) if name else rewritten)
        else:
            plain = qualify(body, "cur")
            if plain is None:
                return False
            group.append(plain.copy())
            items.append(exp.alias_(plain, name) if name else plain)

    base = exp.select("*").from_(from_.this.copy())
    base.select(exp.alias_(exp.Window(this=exp.RowNumber()), "__rid"), copy=False)
    if select.args.get("where"):
        base.set("where", select.args["where"].copy())
    rewritten_select = exp.select(*items).from_(
        exp.Table(
            this=exp.to_identifier(cte_name), alias=exp.TableAlias(this=exp.to_identifier("cur"))
        )
    )
    rewritten_select.set(
        "joins",
        [
            exp.Join(
                this=exp.Table(
                    this=exp.to_identifier(cte_name),
                    alias=exp.TableAlias(this=exp.to_identifier("prev")),
                ),
                on=exp.and_(*conditions, copy=False),
            )
        ],
    )
    rewritten_select.set("group", exp.Group(expressions=group))
    with_ = select.args.get("with_")
    cte = exp.CTE(this=base, alias=exp.TableAlias(this=exp.to_identifier(cte_name)))
    if with_ is not None:
        rewritten_select.set("with_", with_.copy())
        rewritten_select.args["with_"].append("expressions", cte)
    else:
        rewritten_select.set("with_", exp.With(expressions=[cte]))
    for key in list(select.args):
        select.set(key, None)
    for key, value in list(rewritten_select.args.items()):
        select.set(key, value)
    return True


def ignore_nulls_to_array_agg(expression: E, copy: bool = True) -> E:
    """Rewrite ``FIRST_VALUE``/``LAST_VALUE(x IGNORE NULLS) OVER w`` for PostgreSQL, which has no ``IGNORE NULLS``.

    The last non-NULL value of the frame is the last element of the frame's non-NULL values:
    ``(ARRAY_AGG(x) FILTER (WHERE x IS NOT NULL) OVER w)[ARRAY_LENGTH(ARRAY_AGG(x) FILTER (WHERE x IS
    NOT NULL) OVER w, 1)]`` (the first is element 1). An empty frame gives an empty array, whose length
    is NULL, so the result is NULL, as with ``IGNORE NULLS``. The window, named or inline, is copied
    unchanged. ``ARRAY_AGG`` builds an array of the frame for every row, which is quadratic in the
    partition size for a growing frame.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for window in list(expression.find_all(exp.Window)):
        ignoring = window.this
        if not isinstance(ignoring, exp.IgnoreNulls) or not isinstance(
            ignoring.this, (exp.FirstValue, exp.LastValue)
        ):
            continue
        value = ignoring.this.this

        def values(window: exp.Window = window, value: exp.Expr = value) -> exp.Window:
            aggregate = exp.Filter(
                this=exp.ArrayAgg(this=value.copy()),
                expression=exp.Where(
                    this=exp.Not(this=exp.Is(this=value.copy(), expression=exp.null()))
                ),
            )
            framed = window.copy()
            framed.set("this", aggregate)
            return framed

        if isinstance(ignoring.this, exp.LastValue):
            index: exp.Expr = exp.ArraySize(this=values(), expression=exp.Literal.number(1))
        else:
            index = exp.Literal.number(1)
        window.replace(exp.Bracket(this=exp.Paren(this=values()), expressions=[index], offset=1))
    return expression


def _ordered_output_names(
    query: exp.Expr, columns: t.Mapping[str, t.Sequence[str]]
) -> list[str] | None:
    node = query
    while isinstance(node, exp.Subquery):
        node = node.this
    if not isinstance(node, exp.Select):
        return None
    names: list[str] = []
    for projection in node.expressions:
        star = projection.this if isinstance(projection, exp.Column) else projection
        if not isinstance(star, exp.Star):
            names.append(projection.alias_or_name)
            continue
        excluded = {column.name.lower() for column in star.args.get("except_") or []}
        sources: dict[str, exp.Expr] = {}
        from_ = node.args.get("from_")
        if from_ is not None:
            sources[from_.this.alias_or_name] = from_.this
        for join in node.args.get("joins") or []:
            sources[join.this.alias_or_name] = join.this
        if isinstance(projection, exp.Column):
            sources = {k: v for k, v in sources.items() if k.lower() == projection.table.lower()}
        for source in sources.values():
            listed = _source_columns(source, columns)
            if listed is None:
                return None
            names.extend(name for name in listed if name.lower() not in excluded)
    return names


def _source_columns(source: exp.Expr, columns: t.Mapping[str, t.Sequence[str]]) -> list[str] | None:
    if isinstance(source, exp.Subquery):
        return _ordered_output_names(source, columns)
    if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
        name = source.name.lower()
        for known, listed in columns.items():
            if known.lower() == name:
                return list(listed)
        ancestor: exp.Expr | None = source
        while ancestor is not None:
            with_ = ancestor.args.get("with_") if isinstance(ancestor, exp.Query) else None
            for cte in with_.expressions if with_ is not None else []:
                if cte.alias_or_name.lower() == name:
                    return _ordered_output_names(cte.this, columns)
            ancestor = ancestor.parent
    return None


def expand_star_exclude(
    expression: E, columns: t.Mapping[str, t.Sequence[str]], copy: bool = True
) -> E:
    """Write ``* EXCLUDE (a, b)`` and ``t.* EXCLUDE (a)`` as the explicit column list.

    For engines without ``EXCLUDE``/``EXCEPT`` on a star (PostgreSQL). The columns of a table come from
    ``columns`` (table name to its column names in table order, like ``update_to_rebuild``); a ``WITH``
    entry or a derived table is read from its own select list when that names every output. A bare
    ``*`` over several sources expands each source in order, qualified by its alias; over one source the
    columns are unqualified. A ``*`` with ``REPLACE`` or ``RENAME``, a source with unknown columns, or an
    excluded name that is not a column raises ``ValueError``.

    Args:
        expression: the expression to rewrite.
        columns: table name (case-insensitive) to its columns in order.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    # inner selects first, so an outer ``*`` can read the names an inner one expanded to
    for select in reversed(list(expression.find_all(exp.Select))):
        for projection in list(select.expressions):
            star = projection.this if isinstance(projection, exp.Column) else projection
            if not isinstance(star, exp.Star) or not star.args.get("except_"):
                continue
            if star.args.get("replace") or star.args.get("rename"):
                raise ValueError("Star with REPLACE or RENAME cannot be expanded")
            excluded = {column.name.lower() for column in star.args["except_"]}
            sources: dict[str, exp.Expr] = {}
            from_ = select.args.get("from_")
            if from_ is not None:
                sources[from_.this.alias_or_name] = from_.this
            for join in select.args.get("joins") or []:
                sources[join.this.alias_or_name] = join.this
            if isinstance(projection, exp.Column):
                chosen = {k: v for k, v in sources.items() if k.lower() == projection.table.lower()}
            else:
                chosen = sources
            qualified = len(sources) > 1 or isinstance(projection, exp.Column)
            expanded: list[exp.Expr] = []
            for alias, source in chosen.items():
                names = _source_columns(source, columns)
                if names is None:
                    raise ValueError(f"Unknown columns for {alias!r}")
                known = {name.lower() for name in names}
                if not excluded <= known and len(chosen) == 1:
                    raise ValueError(f"{sorted(excluded - known)} are not columns of {alias!r}")
                for name in names:
                    if name.lower() not in excluded:
                        expanded.append(exp.column(name, table=alias if qualified else None))
            if not chosen:
                raise ValueError("Star source not found")
            index = select.expressions.index(projection)
            select.set(
                "expressions",
                [*select.expressions[:index], *expanded, *select.expressions[index + 1 :]],
            )
    return expression


def try_cast_to_input_check(expression: E, copy: bool = True) -> E:
    """Rewrite ``TRY_CAST(x AS T)`` as ``CASE WHEN pg_input_is_valid(CAST(x AS TEXT), 'T') THEN CAST(x AS T) END``.

    PostgreSQL's ``CAST`` raises on a bad value where ``TRY_CAST`` gives NULL; ``pg_input_is_valid``
    (PostgreSQL 16 and later) reports whether the text form of a value is valid input for a type, so the
    cast runs only on values it accepts. A NULL stays NULL. The check reads the text of ``x``, so use it
    for casts from text (a number cast to another numeric type, ``3.7`` to ``INT``, is rejected where
    the cast would round). "Valid" is PostgreSQL's input syntax, not DuckDB's: ``'1e3'`` and ``'12.5'``
    are NULL for ``BIGINT`` (DuckDB gives 1000 and 13) and ``'20200131'`` is a ``DATE`` (DuckDB gives
    NULL). ``tests/test_benchbox_tpcdi_postgres_engines.py`` runs it on PostgreSQL 16 for ``BIGINT``,
    ``DATE`` and ``DECIMAL(15, 5)`` text inputs; other target types are not verified.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for cast in list(expression.find_all(exp.TryCast)):
        target = cast.args["to"]
        type_name = target.sql("postgres")
        check = exp.Anonymous(
            this="pg_input_is_valid",
            expressions=[
                exp.cast(cast.this.copy(), exp.DType.TEXT),
                exp.Literal.string(type_name),
            ],
        )
        safe = exp.Case(
            ifs=[exp.If(this=check, true=exp.Cast(this=cast.this.copy(), to=target.copy()))]
        )
        cast.replace(safe)
    return expression


def create_or_replace_table_to_drop_create(
    expression: E, dialect: str = "postgres", copy: bool = True
) -> exp.Expr:
    """Rewrite ``CREATE OR REPLACE TABLE t AS q`` as ``DROP TABLE IF EXISTS t`` and ``CREATE TABLE t AS q``.

    PostgreSQL has no ``CREATE OR REPLACE TABLE``. The two statements are returned as one
    ``Command`` holding both, separated by ``;``, written in ``dialect``, so apply this rewrite last and
    run the pair in one transaction when readers must not see the table missing. Other statements, and a
    ``CREATE TABLE`` without ``OR REPLACE`` or without a query, are returned unchanged.

    Args:
        expression: the expression to rewrite.
        dialect: the dialect the two statements are written in.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The two statements as one expression, or ``expression``.
    """
    if copy:
        expression = expression.copy()
    if (
        not isinstance(expression, exp.Create)
        or not expression.args.get("replace")
        or str(expression.args.get("kind")).upper() != "TABLE"
        or expression.args.get("expression") is None
    ):
        return expression
    drop = exp.Drop(tables=[expression.this.copy()], kind="TABLE", exists=True)
    expression.set("replace", None)
    statements = f"{drop.sql(dialect)}; {expression.sql(dialect)}"
    return exp.Command(
        this=statements.split(" ", 1)[0], expression=" " + statements.split(" ", 1)[1]
    )


def arg_extremes_to_array_agg(expression: E, copy: bool = True) -> E:
    """Rewrite aggregate ``ARG_MAX(v, k)`` / ``ARG_MIN(v, k)`` as an ordered ``ARRAY_AGG`` element for PostgreSQL.

    ``(ARRAY_AGG(v ORDER BY k DESC) FILTER (WHERE v IS NOT NULL AND k IS NOT NULL))[1]`` (``ASC`` for
    ``ARG_MIN``): the value of the row with the extreme key among the rows where neither is NULL, which
    is DuckDB's rule. An existing ``FILTER`` is kept in the same condition. A window ``ARG_MAX``, which
    PostgreSQL cannot order, is left for ``range_windows_to_self_join``; an ``ARG_MAX`` with a row count
    is left alone.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for node in list(expression.find_all(exp.ArgMax, exp.ArgMin)):
        if node.args.get("count") or isinstance(node.parent, exp.Window):
            continue
        value, key = node.this, node.expression
        present = exp.and_(
            exp.Not(this=exp.Is(this=value.copy(), expression=exp.null())),
            exp.Not(this=exp.Is(this=key.copy(), expression=exp.null())),
            copy=False,
        )
        target: exp.Expr = node
        if isinstance(node.parent, exp.Filter) and node.parent.this is node:
            target = node.parent
            present = exp.and_(node.parent.expression.this.copy(), present, copy=False)
        ordered = exp.Ordered(this=key.copy(), desc=isinstance(node, exp.ArgMax))
        aggregate = exp.Filter(
            this=exp.ArrayAgg(this=exp.Order(this=value.copy(), expressions=[ordered])),
            expression=exp.Where(this=present),
        )
        target.replace(
            exp.Bracket(
                this=exp.Paren(this=aggregate), expressions=[exp.Literal.number(1)], offset=1
            )
        )
    return expression


def regexp_extract_to_regexp_match(expression: E, copy: bool = True) -> E:
    """Rewrite ``REGEXP_EXTRACT(s, p, n)`` for PostgreSQL as an element of ``REGEXP_MATCH``.

    ``CASE WHEN s IS NULL THEN NULL ELSE COALESCE((REGEXP_MATCH(s, p))[n], '') END``: PostgreSQL returns
    the capture groups as an array (NULL when nothing matches), DuckDB returns ``''`` for no match and
    NULL for a NULL ``s``. Group 0 (the whole match) captures the whole pattern as group 1, which
    needs a string-literal pattern. A call with a position, occurrence, flags, a group that is not an
    integer literal, or a non-literal pattern at group 0 is left alone.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for node in list(expression.find_all(exp.RegexpExtract)):
        group = node.args.get("group")
        pattern = node.expression
        number = int(group.name) if isinstance(group, exp.Literal) and group.is_int else None
        if group is None:
            number = 0
        if (
            number is None
            or any(node.args.get(key) for key in ("position", "occurrence", "parameters"))
            or (number == 0 and not pattern.is_string)
        ):
            continue
        if number == 0:
            pattern = exp.Literal.string(f"({pattern.name})")
            number = 1
        match = exp.Bracket(
            this=exp.Paren(
                this=exp.Anonymous(
                    this="regexp_match", expressions=[node.this.copy(), pattern.copy()]
                )
            ),
            expressions=[exp.Literal.number(number)],
            offset=1,
        )
        replacement = exp.Case(
            ifs=[
                exp.If(this=exp.Is(this=node.this.copy(), expression=exp.null()), true=exp.null())
            ],
            default=exp.Coalesce(this=match, expressions=[exp.Literal.string("")]),
        )
        node.replace(replacement)
    return expression


_SAMPLE_AGGREGATE_TYPES = (exp.Stddev, exp.StddevSamp, exp.Variance)
_NATIVE_SAMPLE_AGGREGATES = frozenset({"stddevsamp", "varsamp"})


def _is_sample_aggregate(node: exp.Expr) -> bool:
    if isinstance(node, _SAMPLE_AGGREGATE_TYPES):
        return True
    return (
        isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc))
        and isinstance(node.this, str)
        and node.this.lower() in _NATIVE_SAMPLE_AGGREGATES
        and len(node.expressions) == 1
    )


def _non_null_count(outer: exp.Expr, operand: exp.Expr) -> exp.Expr:
    count_call = outer.copy()
    inner = count_call
    while isinstance(inner, (exp.Filter, exp.Window)):
        inner = inner.this
    count = exp.Count(this=operand.copy())
    if inner is count_call:
        return count
    inner.replace(count)
    return count_call


def _is_row_count_guard(outer: exp.Expr, count_call: exp.Expr) -> bool:
    parent = outer.parent
    return (
        isinstance(parent, exp.If)
        and parent.args.get("true") is outer
        and isinstance(parent.args.get("false"), exp.Null)
        and isinstance(parent.this, exp.GT)
        and parent.this.this == count_call
        and parent.this.expression == exp.Literal.number(1)
    )


def null_for_single_row_sample_aggregates(expression: E, copy: bool = True) -> E:
    """Guard ``STDDEV_SAMP``, ``VAR_SAMP`` and their ``STDDEV`` and ``VARIANCE`` aliases against ClickHouse's ``nan``.

    ClickHouse returns ``nan`` from ``stddevSamp`` and ``varSamp`` over a group with a single
    non-NULL value (and for a group with none), where SQL, and every other engine, returns NULL.
    TPC-DS Q17 reads such groups. Each call becomes ``if(count(x) > 1, stddevSamp(x), NULL)``;
    the count carries the same ``FILTER`` and window as the aggregate, so a NULL input does not
    count and a windowed call guards each frame. Population aggregates are not touched, and a call
    that already carries this exact guard is left alone.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for aggregate in list(
        expression.find_all(*_SAMPLE_AGGREGATE_TYPES, exp.Anonymous, exp.AnonymousAggFunc)
    ):
        if not _is_sample_aggregate(aggregate):
            continue
        outer: exp.Expr = aggregate
        while isinstance(outer.parent, (exp.Filter, exp.Window)) and outer.parent.this is outer:
            outer = outer.parent
        operand = aggregate.expressions[0] if aggregate.expressions else aggregate.this
        count_call = _non_null_count(outer, operand)
        if _is_row_count_guard(outer, count_call):
            continue
        guarded = exp.If(
            this=exp.GT(this=count_call, expression=exp.Literal.number(1)),
            true=outer.copy(),
            false=exp.null(),
        )
        outer.replace(guarded)
    return expression


def _union_branches(node: exp.Expr) -> list[exp.Expr]:
    node = node.unnest()
    if isinstance(node, exp.Union) and not node.args.get("by_name"):
        return _union_branches(node.this) + _union_branches(node.expression)
    return [node]


def _is_union_root(node: exp.Union) -> bool:
    parent = node.parent
    while isinstance(parent, exp.Subquery):
        parent = parent.parent
    return not isinstance(parent, exp.Union)


def _is_star_projection(node: exp.Expr) -> bool:
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star)
    )


def cast_union_null_columns(expression: E, columns: t.Mapping[str, str], copy: bool = True) -> E:
    """Type the bare ``NULL`` literals of named ``UNION`` output columns.

    PostgreSQL types a leading all-``NULL`` column as text, so
    ``SELECT 'a' AS t, NULL AS b UNION SELECT 'b', NULL UNION SELECT 'c', 1`` fails with
    ``UNION types text and integer cannot be matched``. In every ``UNION`` / ``UNION ALL`` chain, for
    each output column whose first-branch name is a key of ``columns``, a bare ``NULL`` at that
    position in any branch becomes ``CAST(NULL AS <type>)``. Other columns, ``NULL`` inside a larger
    expression, ``INTERSECT`` / ``EXCEPT`` and selects outside a ``UNION`` are untouched; a chain
    containing ``BY NAME`` or branches other than plain selects of known equal width is skipped.
    Duplicate first-branch names are not targeted.

    Args:
        expression: the expression to rewrite.
        columns: first-branch output column name (case-insensitive) to the type to cast to.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    types = {name.lower(): exp.DataType.build(type_) for name, type_ in columns.items()}
    if copy:
        expression = expression.copy()
    for union in list(expression.find_all(exp.Union)):
        if not _is_union_root(union):
            continue
        branches = _union_branches(union)
        if not all(isinstance(b, exp.Select) for b in branches):
            continue
        width = len(branches[0].expressions)
        if any(
            len(b.expressions) != width or any(_is_star_projection(e) for e in b.expressions)
            for b in branches
        ):
            continue
        names = [projection.alias_or_name.lower() for projection in branches[0].expressions]
        counts = Counter(names)
        for position, name in enumerate(names):
            data_type = types.get(name)
            if data_type is None or counts[name] != 1:
                continue
            for branch in branches:
                value = branch.expressions[position]
                if isinstance(value, exp.Alias):
                    value = value.this
                if isinstance(value, exp.Null):
                    value.replace(exp.Cast(this=exp.null(), to=data_type.copy()))
    return expression


def distinct_driver_to_derived_table(
    expression: E, columns: t.Sequence[str], copy: bool = True
) -> E:
    """Filter a ``SELECT DISTINCT`` driver table inside a derived table.

    For ``SELECT DISTINCT ... FROM T a [WHERE ...]`` where ``T a`` is the only source (no join) and
    every column reference in the select is one of ``columns`` (qualified by ``a`` or unqualified),
    the select list is a function of those columns alone, so the query reads
    ``FROM (SELECT DISTINCT <columns> FROM T [WHERE <original where>]) AS a`` and the outer ``WHERE``
    is dropped. The distinct values are computed before the select list, which stops an engine
    from evaluating an expensive select list per row of ``T``. A select with any other column
    reference (or a ``*``), a join, ``GROUP BY``, ``HAVING``, an aggregate or window function, a
    subquery, a table modifier such as ``TABLESAMPLE``, or no
    ``DISTINCT`` is untouched.

    Args:
        expression: the expression to rewrite.
        columns: the driver columns (case-insensitive).
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    wanted = {name.lower() for name in columns}
    if copy:
        expression = expression.copy()
    for select in list(expression.find_all(exp.Select)):
        table = select.args["from_"].this if select.args.get("from_") else None
        if (
            not select.args.get("distinct")
            or not isinstance(table, exp.Table)
            or select.args.get("joins")
            or select.args.get("group")
            or select.args.get("having")
            or select.args.get("qualify")
            or select.args.get("windows")
            or any(value for key, value in table.args.items() if key not in _PLAIN_TABLE_ARGS)
            or any(_own_nodes(select, exp.Select, exp.Subquery, exp.Window, exp.Star, exp.AggFunc))
        ):
            continue
        refs = [c for c in _own_nodes(select, exp.Column) if isinstance(c, exp.Column)]
        alias = table.alias_or_name
        if any(ref.name.lower() not in wanted or ref.table not in ("", alias) for ref in refs):
            continue
        where = select.args.get("where")
        inner_where = None
        if where:
            inner_where = where.copy()
            for ref in inner_where.find_all(exp.Column):
                ref.set("table", None)
        inner = exp.Select(
            distinct=exp.Distinct(),
            expressions=[exp.column(name) for name in columns],
            from_=exp.From(
                this=exp.Table(
                    this=table.this.copy(), db=_copy(table, "db"), catalog=_copy(table, "catalog")
                )
            ),
        )
        if inner_where is not None:
            inner.set("where", inner_where)
        select.set("where", None)
        select.set(
            "from_",
            exp.From(
                this=exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias)))
            ),
        )
    return expression


_PLAIN_TABLE_ARGS = ("this", "db", "catalog", "alias")


def _own_nodes(select: exp.Select, *types: type[exp.Expr]) -> t.Iterator[exp.Expr]:
    for key, value in select.args.items():
        if key != "with_":
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, exp.Expr):
                    yield from child.find_all(*types)


def _copy(node: exp.Expr, key: str) -> exp.Expr | None:
    value = node.args.get(key)
    return value.copy() if value else None
