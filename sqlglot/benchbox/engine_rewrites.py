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
from sqlglot.benchbox.rewrites import TABLE_COLUMN_ORDER
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ErrorLevel
from sqlglot.optimizer.scope import traverse_scope

if t.TYPE_CHECKING:
    from typing_extensions import TypeGuard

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


def datafusion_refund_ranks(expression: E, copy: bool = True) -> E:
    """Preserve distinct TPC-DS Q49 ranks on DataFusion, including the one-big-table form.

    Keep both original casts and their overflow checks. DECIMAL(15,4) admits
    denominators below 10^11 units or 10^13 cents. Distinct ratios therefore
    differ by more than 10^-22 or 10^-26 respectively. DataFusion adds four
    fractional digits to the dividend's scale when dividing these decimals.
    """
    if copy:
        expression = expression.copy()
    operand_type = exp.DataType.build("DECIMAL(15, 4)")
    for projection in expression.find_all(exp.Alias):
        name = projection.alias.lower()
        if name not in ("return_ratio", "currency_ratio"):
            continue
        quotient = projection.this.unnest()
        if not isinstance(quotient, exp.Div):
            continue
        numerator = quotient.this.unnest()
        denominator = quotient.expression.unnest()
        if isinstance(denominator, exp.Nullif):
            denominator = denominator.this.unnest()
        if not all(
            isinstance(side, exp.Cast)
            and side.to == operand_type
            and isinstance(side.this, exp.Sum)
            for side in (numerator, denominator)
        ):
            continue
        target = "DECIMAL(29, 18)" if name == "return_ratio" else "DECIMAL(39, 22)"
        quotient.set("this", exp.Cast(this=numerator, to=exp.DataType.build(target)))
    return expression


def exact_sales_totals(expression: E, copy: bool = True) -> E:
    """Keep TPC-DS Q4 and Q66 sales in decimal arithmetic through aggregation.

    Opt in only for the standard and one-big-table queries with decimal sales. Q4
    halves each amount exactly. Q66 divides once per warehouse area, returning
    NULL for zero area. A final ratio may still use floating point.
    """
    if copy:
        expression = expression.copy()
    for projection in expression.find_all(exp.Alias):
        total = projection.this
        if not isinstance(total, exp.Sum):
            continue
        term = total.this.unnest()
        if not isinstance(term, exp.Div):
            continue
        divisor = term.expression.unnest()
        name = projection.alias.lower()
        if name == "year_total" and divisor.is_int and divisor.this == "2":
            if any(cast.to.this in _REAL_TYPES for cast in term.this.find_all(exp.Cast)):
                continue
            half = exp.cast(exp.Literal.string("0.5"), "DECIMAL(2, 1)")
            term.replace(exp.Mul(this=term.this, expression=half))
            continue
        sales = term.this
        if isinstance(sales, exp.Cast) and sales.to.this == exp.DType.DECIMAL:
            sales = sales.this
        if (
            isinstance(sales, exp.Column)
            and name == f"{sales.name.lower()}_per_sq_foot"
            and isinstance(divisor, exp.Column)
            and divisor.name.lower() in ("w_warehouse_sq_ft", "warehouse_w_warehouse_sq_ft")
            and isinstance(projection.parent, exp.Select)
            and (group := projection.parent.args.get("group"))
            and divisor in group.expressions
            and not any(
                group.args.get(key) for key in ("rollup", "cube", "grouping_sets", "totals")
            )
        ):
            quotient = exp.Div(
                this=exp.Sum(this=term.this),
                expression=exp.Nullif(this=divisor, expression=exp.Literal.number(0)),
                typed=term.args.get("typed"),
            )
            quotient.meta.update(term.meta)
            projection.set("this", quotient)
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


def questdb_decimal_in_filters(
    expression: E, decimal_columns: t.Collection[str], copy: bool = True
) -> E:
    tree = expression.copy() if copy else expression
    names = {name.lower() for name in decimal_columns}
    for node in list(tree.find_all(exp.In)):
        column = node.this
        if not isinstance(column, exp.Column) or column.name.lower() not in names:
            continue
        if not node.expressions or not all(
            value.is_number or isinstance(value, exp.Null) for value in node.expressions
        ):
            continue
        target: exp.Expr = node
        while isinstance(target.parent, exp.Paren):
            target = target.parent
        if isinstance(target.parent, exp.Not):
            target = target.parent
        negative = isinstance(target, exp.Not)
        parent = target.parent
        while isinstance(parent, (exp.Paren, exp.And, exp.Or)):
            parent = parent.parent
        if not isinstance(parent, exp.Where):
            continue

        numbers = [value for value in node.expressions if not isinstance(value, exp.Null)]
        if not numbers or (negative and len(numbers) != len(node.expressions)):
            target.replace(exp.false())
            continue
        comparisons = []
        for value in numbers:
            number = value.this if isinstance(value, exp.Neg) else value
            if "." in number.name and not number.name.endswith("m"):
                number.set("this", f"{number.name}m")
            comparisons.append(exp.EQ(this=column.copy(), expression=value))
        matches = exp.or_(*comparisons, copy=False)
        if negative:
            matches = exp.and_(
                exp.not_(exp.Is(this=column.copy(), expression=exp.Null()), copy=False),
                exp.not_(matches, copy=False),
                copy=False,
            )
        target.replace(exp.Paren(this=matches))
    return tree


_QUESTDB_DOUBLE_STATISTICS = (
    exp.Stddev,
    exp.StddevPop,
    exp.StddevSamp,
    exp.Variance,
    exp.VariancePop,
    exp.Corr,
    exp.CovarPop,
    exp.CovarSamp,
    exp.RegrIntercept,
    exp.RegrR2,
    exp.RegrSlope,
)
_QUESTDB_DOUBLE_FUNCTIONS = (*_QUESTDB_DOUBLE_STATISTICS, exp.Exp, exp.Ln, exp.Pow, exp.Sqrt)
_ARITHMETIC = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)
_SAME_TYPE_AS_INPUT = (exp.Abs, exp.Avg, exp.Max, exp.Min, exp.Neg, exp.Round, exp.Sum, exp.Window)


def _arithmetic_inputs(node: exp.Expr) -> list[exp.Expr]:
    """Return the operands that decide the numeric type of ``node``, skipping conditions.

    An untyped quotient has none, because the generator makes its dividend ``DOUBLE``.
    """
    values: list[exp.Expr | None]
    if isinstance(node, exp.Div) and not node.args.get("typed"):
        return []
    if isinstance(node, (*_ARITHMETIC, exp.Nullif)):
        values = [node.this, node.expression]
    elif isinstance(node, _SAME_TYPE_AS_INPUT):
        values = [node.this]
    elif isinstance(node, exp.Coalesce):
        values = [node.this, *node.expressions]
    elif isinstance(node, exp.Case):
        values = [
            *(branch.args.get("true") for branch in node.args["ifs"]),
            node.args.get("default"),
        ]
    elif isinstance(node, exp.If):
        values = [node.args.get("true"), node.args.get("false")]
    else:
        return []
    return [value.unnest() for value in values if value is not None]


def _arithmetic_values(node: exp.Expr) -> t.Iterator[exp.Expr]:
    """Yield the values at the bottom of the arithmetic in ``node``."""
    node = node.unnest()
    inputs = _arithmetic_inputs(node)
    if not inputs:
        yield node
    for value in inputs:
        yield from _arithmetic_values(value)


def _is_approx_percentile(node: exp.Expr) -> bool:
    return isinstance(node, exp.Anonymous) and node.name.upper() == "APPROX_PERCENTILE"


def _is_questdb_double(node: exp.Expr, is_double: t.Callable[[exp.Expr], bool]) -> bool:
    for value in _arithmetic_values(node):
        if isinstance(value, exp.Cast):
            if value.to.this in _REAL_TYPES:
                return True
        elif isinstance(value, exp.Literal):
            if value.is_number and "e" in value.name.lower():
                return True
        elif (
            isinstance(value, (*_QUESTDB_DOUBLE_FUNCTIONS, exp.Div))
            or _is_approx_percentile(value)
            or is_double(value)
        ):
            return True
    return False


def _has_decimal_value(node: exp.Expr, is_decimal: t.Callable[[exp.Expr], bool]) -> bool:
    return is_decimal(node) or any(
        is_decimal(value) or (isinstance(value, exp.Cast) and value.to.this == exp.DType.DECIMAL)
        for value in _arithmetic_values(node)
    )


def _is_fractional_literal(node: exp.Expr) -> bool:
    return (
        isinstance(node, exp.Literal)
        and node.is_number
        and "." in node.name
        and "e" not in node.name.lower()
    )


def _widen_dividend(node: exp.Div) -> None:
    left = node.this
    if not (isinstance(left, exp.Cast) and _decimal_scale(left.to) == 18):
        node.set("this", exp.Cast(this=left, to=exp.DataType.build("DECIMAL(76, 18)")))


def _mark_decimal_literals(node: exp.Expr) -> None:
    """Add QuestDB's ``m`` suffix, without which a fractional literal is a ``DOUBLE``.

    A quotient that becomes decimal this way needs a wide dividend, or it keeps only the few
    decimal places of its operands. A quotient of integers is left to truncate.
    """
    node = node.unnest()
    inputs = _arithmetic_inputs(node)
    if isinstance(node, exp.Div) and any(
        _is_fractional_literal(value) for value in _arithmetic_values(node) if inputs
    ):
        _widen_dividend(node)
    for value in inputs:
        _mark_decimal_literals(value)
    if _is_fractional_literal(node) and not node.name.endswith("m"):
        node.set("this", f"{node.name}m")


def questdb_decimal_division(
    expression: E,
    is_decimal: t.Callable[[exp.Expr], bool],
    copy: bool = True,
    *,
    is_double: t.Callable[[exp.Expr], bool] = lambda node: False,
) -> E:
    """Give both operands of a QuestDB decimal division one numeric type.

    A quotient with a floating operand converts its decimal side to ``DOUBLE``. Any other quotient
    stays decimal, so its fractional literals become decimal literals. A cast, a function that
    returns ``DOUBLE``, an exponent literal and an untyped quotient without a decimal operand are
    recognized as floating inside nested arithmetic. A column is floating only when ``is_double``
    says so.
    """
    tree = expression.copy() if copy else expression
    for node in reversed(list(tree.find_all(exp.Div))):
        left, right = node.this, node.expression
        floating = [_is_questdb_double(term, is_double) for term in (left, right)]
        decimal = [
            not real and _has_decimal_value(term, is_decimal)
            for term, real in zip((left, right), floating)
        ]
        if not any(decimal):
            continue
        if any(floating):
            for key, value, convert in zip(("this", "expression"), (left, right), decimal):
                if convert:
                    node.set(key, exp.cast(value, exp.DType.DOUBLE, copy=False))
        else:
            _mark_decimal_literals(left)
            _mark_decimal_literals(right)
            _widen_dividend(node)
        node.set("typed", True)
    return tree


def _settle_decimal_arithmetic(
    node: exp.Expr,
    is_decimal: t.Callable[[exp.Expr], bool],
    is_double: t.Callable[[exp.Expr], bool],
) -> bool:
    """Give the quotients and literals in ``node`` one type. Return whether it is a ``DOUBLE``."""
    questdb_decimal_division(node, is_decimal, copy=False, is_double=is_double)
    if _is_questdb_double(node, is_double):
        return True
    _mark_decimal_literals(node)
    return False


def questdb_decimal_aggregates(
    expression: E,
    is_decimal: t.Callable[[exp.Expr], bool],
    copy: bool = True,
    *,
    is_double: t.Callable[[exp.Expr], bool] = lambda node: False,
) -> E:
    tree = expression.copy() if copy else expression
    for node in tree.find_all(exp.AggFunc, exp.Anonymous):
        if isinstance(node, exp.Avg):
            value = node.this
            if is_decimal(value) and not (
                isinstance(value, exp.Cast) and _decimal_scale(value.to) == 18
            ):
                if not _settle_decimal_arithmetic(value, is_decimal, is_double):
                    node.set("this", exp.Cast(this=value, to=exp.DataType.build("DECIMAL(76, 18)")))
        elif isinstance(node, _QUESTDB_DOUBLE_STATISTICS):
            for key in ("this", "expression"):
                arg = node.args.get(key)
                if arg is not None and is_decimal(arg):
                    _settle_decimal_arithmetic(arg, is_decimal, is_double)
                    node.set(key, exp.cast(arg, exp.DType.DOUBLE, copy=False))
        elif _is_approx_percentile(node):
            if node.expressions and is_decimal(node.expressions[0]):
                first = node.expressions[0]
                _settle_decimal_arithmetic(first, is_decimal, is_double)
                node.set("expressions", exp.cast(first, exp.DType.DOUBLE, copy=False), index=0)
    return tree


def questdb_decimal_assignments(
    expression: E, columns: t.Mapping[str, t.Mapping[str, str]], copy: bool = True
) -> E:
    tree = expression.copy() if copy else expression
    if not isinstance(tree, exp.Update) or not isinstance(tree.this, exp.Table):
        return tree
    targets = columns.get(tree.this.name.lower())
    if not targets:
        return tree
    types = {name: exp.DataType.build(kind).this for name, kind in targets.items()}

    def is_decimal(node: exp.Expr) -> bool:
        return isinstance(node, exp.Column) and types.get(node.name.lower()) == exp.DType.DECIMAL

    def is_double(node: exp.Expr) -> bool:
        return isinstance(node, exp.Column) and types.get(node.name.lower()) in _REAL_TYPES

    for assignment in tree.expressions:
        if not isinstance(assignment, exp.EQ) or not isinstance(assignment.this, exp.Column):
            continue
        name = assignment.this.name.lower()
        if name not in targets:
            continue
        dtype = exp.DataType.build(targets[name])
        scale = _decimal_scale(dtype)
        value = assignment.expression
        if scale is None or not isinstance(value.unnest(), (exp.Binary, exp.Case)):
            continue
        _settle_decimal_arithmetic(value, is_decimal, is_double)
        rounded = exp.Round(this=value, decimals=exp.Literal.number(scale))
        assignment.set("expression", exp.Cast(this=rounded, to=dtype))
    return tree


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
    dialect: str = "",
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

    ``decimal_scaled_integers`` holds the scaled operands in ``DECIMAL(38, 0)`` for engines without
    ``HUGEINT`` and divides an exact multiple of the divisor, cast to ``DECIMAL(76, 0)``. Trino and
    Presto stop at 38 digits, where that quotient of two ``DECIMAL(38, 0)`` values is already exact,
    so ``dialect`` ``trino``, ``presto`` or ``athena`` keeps 38: intermediate values that need more
    digits make the engine raise an overflow rather than round.

    Args:
        expression: the expression to rewrite.
        operand_scale: decimals of each operand that take part in the division.
        copy: rewrite a copy instead of mutating ``expression``.
        decimal_scaled_integers: use ``DECIMAL`` integers instead of ``HUGEINT``.
        dialect: the write dialect, which limits the ``DECIMAL`` precision.

    Returns:
        The rewritten expression.

    Raises:
        ValueError: when the two scales leave a 38-digit dialect no digit for the quotient.
    """
    if copy:
        expression = expression.copy()
    narrow = decimal_scaled_integers and _targets(dialect, ("athena", "presto", "trino"))
    integer_type = exp.DataType.build("DECIMAL(38, 0)" if decimal_scaled_integers else "INT128")
    casts = [
        node
        for node in expression.find_all(exp.Cast)
        if _decimal_scale(node.to) is not None and isinstance(node.this.unnest(), exp.Div)
    ]
    # Children first, so a division inside an operand is rewritten before its parent copies it.
    for node in reversed(casts):
        scale = t.cast(int, _decimal_scale(node.to))
        if narrow and operand_scale + scale >= 38:
            raise ValueError(
                f"An exact quotient at scale {scale} with operand_scale {operand_scale} needs more "
                f"than the 38 decimal digits {dialect} has"
            )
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
            wide_integer = exp.DataType.build(f"DECIMAL({38 if narrow else 76}, 0)")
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
        interval = exp.Interval(this=exp.Literal.string(str(count)), unit=exp.var(unit))
        start = (exp.Sub if amount > 0 else exp.Add)(this=start, expression=interval)
    return start


def interval_range_frames_to_day_offsets(expression: E, copy: bool = True) -> E:
    """Write a calendar ``RANGE`` offset such as ``1 year -1 day`` as each row's number of days.

    Trino takes a ``RANGE`` offset that is a year-month or a day-time interval, not a mix of both, and
    the number of days in ``INTERVAL '1 year -1 day'`` is 365 or 366 depending on the row. The offset
    is an expression evaluated per row, so ``ORDER BY d RANGE BETWEEN INTERVAL '1 year -1 day'
    PRECEDING AND CURRENT ROW`` becomes::

        RANGE BETWEEN COALESCE(DATE_DIFF('DAY', d - INTERVAL '1' YEAR + INTERVAL '1' DAY, d), 0)
            * INTERVAL '1' DAY PRECEDING AND CURRENT ROW

    The start is computed as DuckDB does, months first and then days. A ``NULL`` key gets offset 0,
    because Trino rejects a ``NULL`` offset; its frame is its ``NULL`` peers for any offset.

    Only a frame ``<interval> PRECEDING AND CURRENT ROW`` over one ascending ``ORDER BY`` key is
    rewritten, and only when the interval has both a month and a day part and its start cannot fall
    after the row (months positive, and no more than 28 days taken back per month). Sub-day parts,
    descending keys and other frames are left alone. The key must be a ``DATE`` or a ``TIMESTAMP``
    without a time zone.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for spec, order, months, days in _calendar_preceding_frames(expression):
        if months <= 0 or not days or -days > 28 * months:
            continue
        key = order.this
        start = _frame_start(spec.args["start"], key)
        if start is None:
            continue
        span = exp.DateDiff(this=key.copy(), expression=start, unit=exp.var("DAY"))
        spec.set(
            "start",
            exp.Mul(
                this=exp.Coalesce(this=span, expressions=[exp.Literal.number(0)]),
                expression=exp.Interval(this=exp.Literal.string("1"), unit=exp.var("DAY")),
            ),
        )
    return expression


def year_range_frames_to_numeric_key(
    expression: E, columns: t.Mapping[str, t.Mapping[str, str]], copy: bool = True
) -> E:
    """Write an "N years minus one day" ``RANGE`` frame over a numeric key with a constant offset.

    CedarDB refuses a ``RANGE`` frame with a date key and such an interval, and rewriting it as a
    self-join (``range_windows_to_self_join``) makes a very large intermediate result. The number of
    days in the frame depends on the row, but not in a key that gives every month 31 days and every
    year 12 months, so ``ORDER BY d RANGE BETWEEN INTERVAL '1 year -1 day' PRECEDING AND CURRENT
    ROW`` becomes::

        ORDER BY CAST(EXTRACT(YEAR FROM d) * 372 + EXTRACT(MONTH FROM d) * 31 + EXTRACT(DAY FROM d)
            AS BIGINT) RANGE BETWEEN 371 PRECEDING AND CURRENT ROW

    The frame holds the dates after the same month and day N years earlier, which is what DuckDB
    selects, 29 February included. The key orders dates as ``d`` does, so ties and ``NULL`` peers
    are unchanged.

    Only a frame ``<interval> PRECEDING AND CURRENT ROW`` over one ascending ``ORDER BY`` key is
    rewritten, and only for an interval of a whole number of years and minus one day; every other
    interval is left alone. The numeric key drops a time of day, so the key must be known to be a
    ``DATE``: a ``CAST`` to ``DATE``, or a column that ``columns`` types as ``DATE``, followed
    through CTEs, derived tables and unions. Otherwise the frame is left alone.

    Args:
        expression: the expression to rewrite.
        columns: table name (case-insensitive) to its column types.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    types = {
        table.lower(): {name.lower(): value for name, value in spec.items()}
        for table, spec in columns.items()
    }
    for spec, order, months, days in _calendar_preceding_frames(expression):
        if months <= 0 or months % 12 or days != -1:
            continue
        key = order.this
        if not _is_date(key, types):
            continue
        year, month, day = (
            exp.Extract(this=exp.var(part), expression=key.copy())
            for part in ("YEAR", "MONTH", "DAY")
        )
        number = exp.Add(
            this=exp.Add(
                this=exp.Mul(this=year, expression=exp.Literal.number(372)),
                expression=exp.Mul(this=month, expression=exp.Literal.number(31)),
            ),
            expression=day,
        )
        order.set("this", exp.cast(number, "BIGINT", copy=False))
        spec.set("start", exp.Literal.number(months // 12 * 372 - 1))
    return expression


def _is_date(key: exp.Expr, types: dict[str, dict[str, str]]) -> bool:
    if isinstance(key, exp.Cast):
        return key.to.this == exp.DType.DATE
    select = key.find_ancestor(exp.Select)
    if not isinstance(key, exp.Column) or select is None:
        return False
    declared = _source_type(select, key.table.lower(), key.name.lower(), types, ())
    return declared is not None and exp.DataType.build(declared).this == exp.DType.DATE


def _calendar_preceding_frames(
    expression: exp.Expr,
) -> t.Iterator[tuple[exp.Expr, exp.Expr, int, int]]:
    """Frames ``<calendar interval> PRECEDING AND CURRENT ROW`` over one ascending key.

    Yields the frame, the ``ORDER BY`` term and the interval's months and days; a named window's
    definition is a window too. Intervals with a sub-day part are skipped.
    """
    for window in list(expression.find_all(exp.Window)):
        spec = window.args.get("spec")
        order = window.args.get("order")
        if (
            spec is None
            or order is None
            or len(order.expressions) != 1
            or order.expressions[0].args.get("desc")
            or str(spec.args.get("kind")).upper() != "RANGE"
            or str(spec.args.get("start_side")).upper() != "PRECEDING"
            or str(spec.args.get("end")).upper() != "CURRENT ROW"
            or spec.args.get("exclude")
        ):
            continue
        offset = spec.args.get("start")
        if not isinstance(offset, exp.Interval) or not isinstance(offset.this, exp.Literal):
            continue
        unit = offset.args.get("unit")
        parts = _interval_parts(
            f"{offset.this.name} {unit.name}" if unit is not None else offset.this.name
        )
        if parts is not None:
            yield (spec, order.expressions[0], *parts)


def year_window_extremes_to_month_joins(
    expression: E,
    columns: t.Mapping[str, t.Mapping[str, str]],
    copy: bool = True,
    partition_null_safe: bool = True,
) -> E:
    """Compute extremes over an "N years minus one day" ``RANGE`` frame with joins on whole months.

    A ``SELECT`` over one table or CTE whose window functions are ``MAX``, ``MIN``, ``ARG_MAX`` or
    ``ARG_MIN`` over one such frame, ordered by a ``DATE`` column, becomes a join of each row to
    three extremes: the running one of the row's month, that of the whole months between and that of
    the first month from the frame start on. Engines without calendar ``RANGE`` frames run it, and
    nothing is joined row-to-row across a year as ``range_windows_to_self_join`` does.

    ``ARG_MAX(d, key)`` and ``ARG_MIN(d, key)`` are rewritten only when ``d`` is the frame's order
    column and ``key`` is ``x * n + DATE_DIFF('day', epoch, d)`` or ``x * n - DATE_DIFF(...)`` with an
    ``x`` cast to an integer type, a literal date ``epoch`` and an integer ``n`` of at least ten
    million, which exceeds twice any distance between two dates, so
    the date is decoded from the extreme of ``key``, before or after ``epoch``. Other shapes are left
    alone.

    Args:
        expression: the expression to rewrite.
        columns: column types by table, used to require a ``DATE`` order key.
        copy: rewrite a copy instead of mutating ``expression``.
        partition_null_safe: match partition columns with ``IS NOT DISTINCT FROM``; pass False
            when they are never NULL.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    types = {
        table.lower(): {name.lower(): value for name, value in spec.items()}
        for table, spec in columns.items()
    }
    years = {
        id(spec): months // 12
        for spec, order, months, days in _calendar_preceding_frames(expression)
        if months > 0 and not months % 12 and days == -1 and _is_date(order.this, types)
    }
    selects = [
        select
        for select in expression.find_all(exp.Select)
        if any(window.parent_select is select for window in select.find_all(exp.Window))
    ]
    for index, select in enumerate(selects):
        _month_join_select(select, years, f"__m{index}", partition_null_safe)
    return expression


def _window_extreme(
    select: exp.Select, window: exp.Window
) -> tuple[exp.Window, str, exp.Expr, tuple[exp.Expr, str, int] | None] | None:
    """``(frame definition, MAX or MIN, its argument, date decoding)`` of a rewritable window."""
    definition = window
    if window.alias and window.args.get("spec") is None:
        named = {w.this.name.lower(): w for w in select.args.get("windows") or []}
        if window.args.get("partition_by") or window.args.get("order"):
            return None
        definition = named.get(window.alias.lower(), window)
    order, function = definition.args.get("order"), window.this
    if definition.alias or order is None:
        return None
    if isinstance(function, (exp.Max, exp.Min)) and not function.expressions:
        return definition, type(function).__name__.upper(), function.this, None
    if not isinstance(function, (exp.ArgMax, exp.ArgMin)) or function.args.get("count"):
        return None
    date, key = order.expressions[0].this, function.expression
    if function.this != date or not isinstance(key, (exp.Add, exp.Sub)):
        return None
    scaled, days = key.this, key.expression
    if not (
        isinstance(scaled, exp.Mul)
        and isinstance(scaled.this, exp.Cast)
        and scaled.this.to.this in exp.DataType.INTEGER_TYPES
        and scaled.expression.is_int
        and int(scaled.expression.name) >= 10_000_000
        and isinstance(days, exp.DateDiff)
        and days.text("unit").upper() == "DAY"
        and days.this == date
        and isinstance(days.expression, exp.Cast)
        and isinstance(days.expression.this, exp.Literal)
    ):
        return None
    sign = "" if isinstance(key, exp.Add) else "-"
    decode = (days.expression, sign, int(scaled.expression.name))
    return definition, "MAX" if isinstance(function, exp.ArgMax) else "MIN", key, decode


def _decoded_date(key: str, epoch: exp.Expr, sign: str, modulus: int) -> exp.Expr:
    """The date whose signed day count from ``epoch`` is the remainder of ``key`` nearest zero.

    ``MOD`` is called by name because drivers with ``%s`` placeholders reject the operator.
    """
    half, divisor = modulus // 2, exp.Literal.number(modulus)

    def mod(value: str) -> exp.Expr:
        return exp.Anonymous(this="MOD", expressions=[exp.condition(value), divisor.copy()])

    shifted = mod(f"{sign}({key}) + {half}")
    days = exp.Sub(
        this=exp.Anonymous(
            this="MOD",
            expressions=[exp.Add(this=shifted, expression=divisor.copy()), divisor.copy()],
        ),
        expression=exp.Literal.number(half),
    )
    added = exp.DateAdd(this=epoch.copy(), expression=exp.cast(days, "INT"), unit=exp.var("DAY"))
    return exp.cast(added, "DATE")


def _month_join_select(
    select: exp.Select, years: dict[int, int], prefix: str, partition_null_safe: bool
) -> None:
    source = select.args.get("from_")
    kept = ("expressions", "from_", "where", "windows", "with_")
    if (
        source is None
        or not isinstance(source.this, exp.Table)
        or any(value for arg, value in select.args.items() if arg not in kept)
    ):
        return
    names: list[exp.Identifier] = []
    outputs: list[exp.Identifier] = []
    plain: list[exp.Expr] = []
    extremes: list[tuple[int, str, exp.Expr, tuple[exp.Expr, str, int] | None]] = []
    frames: dict[str, exp.Window] = {}
    for position, item in enumerate(select.expressions):
        if isinstance(item, exp.Alias):
            name, body = item.args.get("alias"), item.this
        else:
            name, body = item.this if isinstance(item, exp.Column) else None, item
        if not isinstance(name, exp.Identifier) or item.is_star:
            return
        outputs.append(name)
        if not body.find(exp.Window):
            names.append(name)
            plain.append(exp.alias_(body.copy(), name.copy()))
            continue
        found = _window_extreme(select, body) if isinstance(body, exp.Window) else None
        if found is None or id(found[0].args.get("spec")) not in years:
            return
        definition, kind, argument, decode = found
        partition = definition.args.get("partition_by") or []
        signature = [part.sql() for part in (*partition, definition.args["order"])]
        frames[repr((signature, definition.args["spec"].sql()))] = definition
        extremes.append((position, kind, argument, decode))
    if len(frames) != 1:
        return

    definition = next(iter(frames.values()))
    months = years[id(definition.args["spec"])] * 12
    ordered = definition.args["order"].expressions[0]
    date = ordered.this
    partition = definition.args.get("partition_by") or []
    parts = [f"__p{i}" for i in range(len(partition))]
    values = [f"__v{i}" for i in range(len(extremes))]
    start = exp.cast(
        exp.condition(f"__key - INTERVAL '{months // 12}' YEAR + INTERVAL '1' DAY").transform(
            lambda node: date.copy() if node.sql() == "__key" else node
        ),
        "DATE",
    )

    def month(value: exp.Expr) -> exp.Expr:
        template = exp.condition("EXTRACT(YEAR FROM __key) * 12 + EXTRACT(MONTH FROM __key)")
        return template.transform(lambda node: value.copy() if node.sql() == "__key" else node)

    keyed = exp.select(
        *plain,
        *(exp.alias_(part.copy(), alias) for part, alias in zip(partition, parts)),
        exp.alias_(date.copy(), "__d"),
        exp.alias_(start.copy(), "__s"),
        exp.alias_(month(date), "__m"),
        exp.alias_(month(start), "__sm"),
        *(
            exp.alias_(argument.copy(), value)
            for (_, _, argument, _), value in zip(extremes, values)
        ),
    ).from_(source.this.copy())
    if select.args.get("where"):
        keyed.set("where", select.args["where"].copy())

    keyed_name, running_name, monthly_name, middle_name, edge_name = (
        f"{prefix}_{role}" for role in ("keyed", "running", "monthly", "middle", "edge")
    )
    same = "IS NOT DISTINCT FROM" if partition_null_safe else "="

    def on(left: str, right: str, *conditions: str) -> str:
        return " AND ".join([*(f"{left}.{p} {same} {right}.{p}" for p in parts), *conditions])

    def aggregated(table: str) -> list[str]:
        return [f"{kind}({table}{v}) AS {v}" for (_, kind, _, _), v in zip(extremes, values)]

    order = "DESC" if ordered.args.get("desc") else "ASC"
    over = f"PARTITION BY {', '.join([*parts, '__m'])} ORDER BY __d {order} NULLS FIRST"
    running = exp.select(
        *(exp.column(name.copy()) for name in names),
        *parts,
        "__s",
        "__m",
        *(f"{kind}({v}) OVER ({over}) AS {v}" for (_, kind, _, _), v in zip(extremes, values)),
    ).from_(keyed_name)
    monthly = exp.select(*parts, "__m", *aggregated("")).from_(keyed_name).group_by(*parts, "__m")
    month_keys = [f"a.{key}" for key in (*parts, "__m")]
    middle = (
        exp.select(*month_keys, *aggregated("b."))
        .from_(f"{monthly_name} AS a")
        .join(
            f"{monthly_name} AS b",
            on=on("b", "a", f"b.__m >= a.__m - {months - 1}", "b.__m < a.__m"),
            join_type="left",
        )
        .group_by(*month_keys)
    )
    start_keys = [f"s.{key}" for key in (*parts, "__s")]
    starts = exp.select(*parts, "__s", "__sm").distinct().from_(keyed_name)
    edge = (
        exp.select(*start_keys, *aggregated("p."))
        .from_(starts.subquery("s"))
        .join(f"{keyed_name} AS p", on=on("p", "s", "p.__m = s.__sm", "p.__d >= s.__s"))
        .group_by(*start_keys)
    )

    items: list[exp.Expr] = [exp.column(name.copy(), table="r") for name in outputs]
    for (position, kind, _, decode), value in zip(extremes, values):
        sides = [f"r.{value}", f"m.{value}", f"e.{value}"]
        rotated = [f"COALESCE({', '.join(sides[i:] + sides[:i])})" for i in range(3)]
        merged = f"{'GREATEST' if kind == 'MAX' else 'LEAST'}({', '.join(rotated)})"
        result = exp.condition(merged) if decode is None else _decoded_date(merged, *decode)
        items[position] = exp.alias_(result, outputs[position].copy())

    rewritten = (
        exp.select(*items)
        .from_(f"{running_name} AS r")
        .join(f"{middle_name} AS m", on=on("m", "r", "m.__m = r.__m"), join_type="left")
        .join(f"{edge_name} AS e", on=on("e", "r", "e.__s = r.__s"), join_type="left")
    )
    with_ = select.args.get("with_")
    rewritten.set(
        "with_",
        exp.With(
            expressions=[
                *(with_.expressions if with_ else []),
                *(
                    exp.CTE(this=body, alias=exp.TableAlias(this=exp.to_identifier(name)))
                    for name, body in (
                        (keyed_name, keyed),
                        (running_name, running),
                        (monthly_name, monthly),
                        (middle_name, middle),
                        (edge_name, edge),
                    )
                ),
            ],
            recursive=with_.args.get("recursive") if with_ else None,
        ),
    )
    for key in list(select.args):
        select.set(key, None)
    for key, node in list(rewritten.args.items()):
        select.set(key, node)


def range_windows_to_self_join(
    expression: E, copy: bool = True, partition_null_safe: bool = True, dialect: str = ""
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
        dialect: the write dialect. Spark and Databricks reject ``ROW_NUMBER() OVER ()``, so for
            them the row ids are numbered ``OVER (ORDER BY NULL)``. Only ``cur.__rid`` is read,
            to tell rows apart, so the order they are numbered in does not matter.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    ordered_ids = _targets(dialect, ("databricks", "spark"))
    counter = 0
    for select in list(expression.find_all(exp.Select)):
        if _rewrite_range_select(select, f"__w{counter}", partition_null_safe, ordered_ids):
            counter += 1
    return expression


def _rewrite_range_select(
    select: exp.Select, cte_name: str, partition_null_safe: bool, ordered_ids: bool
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
    row_id = exp.Window(this=exp.RowNumber())
    if ordered_ids:
        row_id.set("order", exp.Order(expressions=[exp.Ordered(this=exp.null(), nulls_first=True)]))
    base.select(exp.alias_(row_id, "__rid"), copy=False)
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


# Write dialects where a new table takes an old one's name with ``ALTER TABLE new RENAME TO name``.
# The value is how many leading qualifiers ``name`` may carry: none, the schema, or schema and catalog.
_RENAME_TO_QUALIFIERS: dict[str, tuple[str, ...]] = {
    "duckdb": (),
    "postgres": (),
    "redshift": (),
    "sqlite": (),
    # An unqualified name means the current schema, so both qualifiers are kept; a catalog is allowed:
    # https://docs.databricks.com/aws/en/sql/language-manual/sql-ref-syntax-ddl-alter-table
    # ("For Unity Catalog tables, the to_table_name must be within the same catalog as table_name.
    # For other tables, the to_table_name must be within the same schema as table_name.")
    "databricks": ("db", "catalog"),
    "spark": ("db",),
    "presto": ("db", "catalog"),
    "trino": ("db", "catalog"),
}


def _reads_table(statement: exp.Create, target: exp.Table) -> bool:
    """Whether ``statement`` names ``target`` anywhere besides as the table it creates.

    An omitted schema or catalog matches any, so a doubtful name counts as a read.
    """
    name = target.name.lower()
    return any(
        table is not target
        and table.name.lower() == name
        and all(
            not table.text(key)
            or not target.text(key)
            or table.text(key).lower() == target.text(key).lower()
            for key in ("db", "catalog")
        )
        for table in statement.find_all(exp.Table)
    )


def _replace_table_from_itself(create: exp.Create, target: exp.Table, dialect: str) -> list[str]:
    """Statements that build the result of ``create`` beside ``target``, then give it that name."""
    name = dialect.lower()
    if name not in _RENAME_TO_QUALIFIERS and name not in ("doris", "starrocks"):
        raise ValueError(
            f"CREATE OR REPLACE TABLE {target.name} reads the table it replaces and no safe "
            f"rewrite is known for dialect {dialect!r}"
        )

    old = target.copy()
    identifier = exp.to_identifier(
        f"{target.name}__bb_rebuild", quoted=target.this.args.get("quoted")
    )
    target.set("this", identifier)
    statements = [create.sql(dialect)]
    bare = exp.Table(this=identifier.copy()).sql(dialect)

    if name == "doris":
        # One atomic statement: the new table takes the name and the old one is dropped.
        statements.append(
            f"ALTER TABLE {old.sql(dialect)} REPLACE WITH TABLE {bare} PROPERTIES ('swap' = 'false')"
        )
    elif name == "starrocks":
        # The swap is atomic and leaves the old rows under the new name.
        statements.append(f"ALTER TABLE {old.sql(dialect)} SWAP WITH {bare}")
        statements.append(exp.Drop(tables=[target.copy()], kind="TABLE").sql(dialect))
    else:
        renamed = exp.Table(this=old.this.copy())
        for key in _RENAME_TO_QUALIFIERS[name]:
            if old.args.get(key):
                renamed.set(key, old.args[key].copy())
        statements.append(exp.Drop(tables=[old], kind="TABLE", exists=True).sql(dialect))
        statements.append(f"ALTER TABLE {target.sql(dialect)} RENAME TO {renamed.sql(dialect)}")

    return statements


def try_cast_to_pattern_check(expression: E, copy: bool = True) -> E:
    """Rewrite ``TRY_CAST(text AS BIGINT | DECIMAL(p, s))`` for PostgreSQL-family engines with patterns.

    For CedarDB, which has no ``pg_input_is_valid`` (``try_cast_to_input_check`` uses it). Text is
    accepted when it is, between optional whitespace, a signed plain number (``12``, ``-12.5``,
    ``.5``) or one with an exponent of at most two digits (``1e3``). A fraction rounds half away
    from zero at the target scale, as in DuckDB. Every other text, and a value that does not fit the
    target, gives NULL: each ``CAST`` sees only text or numbers already checked, so none can raise.
    Exponent forms are read through ``DOUBLE PRECISION`` and are exact only to its precision.
    DuckDB's other spellings (``1_000``, ``0x1F``, ``inf``) give NULL.

    Only ``TRY_CAST`` is rewritten, and ``x`` is read as text.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.

    Raises:
        ValueError: for a ``TRY_CAST`` to another type, or a ``DECIMAL`` without precision or above
            36 digits, rather than leave a ``TRY_CAST`` that these dialects write as ``CAST``.
    """
    if copy:
        expression = expression.copy()
    for cast in reversed(list(expression.find_all(exp.TryCast))):
        cast.replace(_pattern_checked_cast(cast.this, cast.args["to"]))
    return expression


def _pattern_checked_cast(operand: exp.Expr, target: exp.DataType) -> exp.Expr:
    params = [int(param.name) for param in target.expressions]
    if target.this == exp.DType.BIGINT:
        digits, scale = 19, 0
    elif target.this == exp.DType.DECIMAL and params and params[0] <= 36:
        scale = params[1] if len(params) > 1 else 0
        digits = params[0] - scale
    else:
        raise ValueError(f"TRY_CAST to {target.sql('postgres')} has no pattern check")

    text = exp.cast(operand.copy(), exp.DType.TEXT)
    whole = rf"(0+|0*[0-9]{{1,{digits}}})" if digits else "0+"
    plain = rf"^\s*[+-]?({whole}(\.[0-9]*)?|\.[0-9]+)\s*$"
    scientific = r"^\s*[+-]?([0-9]{1,38}(\.[0-9]{0,38})?|\.[0-9]{1,38})[eE][+-]?[0-9]{1,2}\s*$"
    # Drops whitespace, a plus sign and the digits past the one that decides the rounding.
    trimmed = exp.RegexpReplace(
        this=text.copy(),
        expression=exp.Literal.string(
            rf"^\s*\+?(-?[0-9]*(\.[0-9]{{1,{scale + 1}}})?)\.?[0-9]*\s*$"
        ),
        replacement=exp.Literal.string(r"\1"),
    )
    # One whole digit more than the target, for a value that rounds up out of it.
    wide = exp.DataType.build(f"DECIMAL({digits + scale + 2}, {scale + 1})")
    # A DOUBLE keeps every decimal that fits, so that only the ROUND below rounds it.
    unrounded = exp.DataType.build(f"DECIMAL(38, {37 - digits})")
    double = exp.cast(text.copy(), exp.DType.DOUBLE)
    in_range = exp.LT(
        this=exp.Abs(this=double.copy()), expression=exp.Literal.number(f"1e{digits}")
    )
    number = exp.Case(
        ifs=[
            exp.If(
                this=exp.RegexpLike(this=text.copy(), expression=exp.Literal.string(plain)),
                true=exp.Cast(this=trimmed, to=wide.copy()),
            ),
            exp.If(
                this=exp.RegexpLike(this=text, expression=exp.Literal.string(scientific)),
                true=exp.Cast(
                    this=exp.Case(ifs=[exp.If(this=in_range, true=double)]), to=unrounded
                ),
            ),
        ]
    )
    rounded = exp.Round(this=number.copy(), decimals=exp.Literal.number(scale))
    if target.this == exp.DType.BIGINT:
        fits: exp.Expr = exp.Between(
            this=rounded,
            low=exp.Literal.number("-9223372036854775808"),
            high=exp.Literal.number("9223372036854775807"),
        )
    else:
        fits = exp.LT(this=exp.Abs(this=rounded), expression=exp.Literal.number("1" + "0" * digits))
    # The rounded value, so that the last cast has nothing to round: DuckDB 1.4 rejects a value
    # that fits only after its cast rounds it.
    return exp.Cast(this=exp.Case(ifs=[exp.If(this=fits, true=rounded.copy())]), to=target.copy())


def cast_time_to_text(expression: E, copy: bool = True) -> E:
    """Rewrite ``CAST(x AS TIME)`` as the text ``HH:MM:SS`` of ``x``, for engines that store times as text.

    Where a table holds its ``TIME`` column as a string (StarRocks, Doris, Spark), comparing it with
    ``CAST(x AS TIME)`` fails or silently matches nothing: Spark has no ``TIME`` and casts to a
    timestamp. ``x`` must be a date-time value. Fractions of a second are dropped.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for cast in reversed(list(expression.find_all(exp.Cast))):
        if cast.args["to"].this == exp.DType.TIME and not cast.this.is_string:
            replacement = exp.TimeToStr(this=cast.this, format=exp.Literal.string("%H:%M:%S"))
            if cast is expression:
                return replacement  # type: ignore[return-value]
            cast.replace(replacement)
    return expression


def cast_concat_operands_to_text(expression: E, copy: bool = True) -> E:
    """Cast every operand of ``CONCAT`` that is not a string literal to text.

    DuckDB's ``CONCAT`` takes any type and skips NULLs, which other dialects write as
    ``COALESCE(x, '')``. Spark's ANSI mode then casts ``''`` to the type of ``x`` and fails for a
    number or a date. Casting ``x`` first leaves a string unchanged.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    # Innermost first, so that copying an outer operand carries the casts already made inside it.
    for concat in reversed(list(expression.find_all(exp.Concat))):
        for operand in list(concat.expressions):
            if not operand.is_string and not (
                isinstance(operand, exp.Cast) and operand.args["to"].this in exp.DataType.TEXT_TYPES
            ):
                operand.replace(exp.cast(operand.copy(), exp.DType.TEXT, copy=False))
    return expression


def create_or_replace_table_to_drop_create(
    expression: E, dialect: str = "postgres", copy: bool = True
) -> exp.Expr:
    """Rewrite ``CREATE OR REPLACE TABLE t AS q`` for engines where it cannot be used.

    When ``q`` does not read ``t`` the result is ``DROP TABLE IF EXISTS t`` and
    ``CREATE TABLE t AS q``. When it does, dropping first would destroy the rows ``q`` reads, so
    the result is built as ``t__bb_rebuild`` and takes the name afterwards: ``REPLACE WITH TABLE``
    on Doris; ``SWAP WITH`` then a drop of the old rows on StarRocks; ``DROP TABLE`` then
    ``RENAME TO`` on DuckDB, PostgreSQL, Redshift, SQLite, Spark, Databricks, Presto and Trino.
    No statement drops anything before ``q`` has been read, and ``t__bb_rebuild`` is never dropped
    before it is created: if a run stops part way, that table may hold the only copy of the rows,
    and the next ``CREATE TABLE`` fails on it until someone has looked.

    The statements are returned as one ``Command``, separated by ``;``, written in ``dialect``, so
    apply this rewrite last, stop at the first statement that fails, and run them in one transaction
    where readers must not see the table missing. Other statements, and a ``CREATE TABLE`` without
    ``OR REPLACE`` or without a query, are returned unchanged.

    Args:
        expression: the expression to rewrite.
        dialect: the dialect the statements are written in.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The statements as one expression, or ``expression``.

    Raises:
        ValueError: when ``q`` reads ``t`` and no safe form is known for ``dialect``.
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
    target = expression.this
    if isinstance(target, exp.Schema):
        target = target.this
    expression.set("replace", None)
    if isinstance(target, exp.Table) and _reads_table(expression, target):
        statements = "; ".join(_replace_table_from_itself(expression, target, dialect))
    else:
        drop = exp.Drop(tables=[expression.this.copy()], kind="TABLE", exists=True)
        statements = f"{drop.sql(dialect)}; {expression.sql(dialect)}"
    return exp.Command(
        this=statements.split(" ", 1)[0], expression=" " + statements.split(" ", 1)[1]
    )


def _hoist_with_into_query(create: exp.Create) -> exp.Query:
    query = create.expression
    outer_with = create.args.get("with_")
    if outer_with is not None:
        _move_with_into_query(query, outer_with, "rebuild_table_keeping_definition")
    return query


def rebuild_table_keeping_definition(
    expression: E, dialect: str = "clickhouse", copy: bool = True
) -> exp.Expr:
    """Rebuild a table from itself without letting the query redefine its columns, for ClickHouse.

    ``update_to_rebuild`` writes ``CREATE OR REPLACE TABLE t AS q``, where ``q`` reads ``t``.
    ClickHouse takes the new column types from ``q``, which makes columns ``Nullable``. This writes
    ``DROP TABLE IF EXISTS t__rebuilt``, ``CREATE TABLE t__rebuilt AS t`` (the definition of ``t``),
    ``INSERT INTO t__rebuilt q SETTINGS insert_null_as_default = 0`` (a ``NULL`` for a column that
    is not ``Nullable`` fails rather than becoming a default), ``EXCHANGE TABLES t AND t__rebuilt``
    and ``DROP TABLE t__rebuilt``, as one ``Command`` separated by ``;``. ``EXCHANGE TABLES`` needs
    an ``Atomic`` database. Apply it after every other rewrite, including any that renames ``t``,
    and stop at the first statement that fails.

    The insert is positional, so only a statement ``update_to_rebuild`` wrote, which returns the
    columns of ``t`` in their order, is accepted: a self-reading query written any other way is
    refused. The name ``t__rebuilt`` is reserved for this rewrite, which drops it before creating
    it. The query is generated strictly, so SQL ClickHouse cannot express is an error.

    A ``WITH`` before the ``CREATE`` moves into the query. The query reads ``t`` only if it names a
    table with the qualifiers of ``t`` that no ``WITH`` binds. A ``CREATE OR REPLACE TABLE`` whose
    query does not read its target, a temporary table and one with a column list are returned
    unchanged.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect; only ``clickhouse`` is rewritten.
        copy: part of the rewrite signature; the statements are a new node and ``expression`` is
            never changed.

    Returns:
        The statements as one expression, or ``expression``.

    Raises:
        ValueError: the query reads ``t`` and ``update_to_rebuild`` did not write the statement,
            or a CTE name is defined both before the ``CREATE`` and in its query.
        UnsupportedError: the query holds SQL the ClickHouse generator cannot express.
    """
    if (
        not _targets(dialect, ("clickhouse",))
        or not isinstance(expression, exp.Create)
        or not expression.args.get("replace")
        or str(expression.args.get("kind")).upper() != "TABLE"
        or not isinstance(expression.this, exp.Table)
        or not isinstance(expression.expression, exp.Query)
        or expression.find(exp.TemporaryProperty)
    ):
        return expression

    candidate = expression.copy()
    query = _hoist_with_into_query(candidate)
    target = candidate.this
    if not any(
        isinstance(source, exp.Table)
        and [part.name.lower() for part in source.parts]
        == [part.name.lower() for part in target.parts]
        for scope in traverse_scope(query)
        for source in scope.sources.values()
    ):
        return expression
    if not candidate.meta.get(TABLE_COLUMN_ORDER):
        raise ValueError(
            "rebuild_table_keeping_definition: the query reads "
            f"{target.sql(dialect)} but its column order is unknown; build it with update_to_rebuild"
        )
    rebuilt = target.copy()
    name = target.this
    rebuilt.set(
        "this", exp.to_identifier(f"{name.this}__rebuilt", quoted=name.args.get("quoted", False))
    )
    setting = exp.EQ(this=exp.var("insert_null_as_default"), expression=exp.Literal.number(0))
    query.set("settings", [*(query.args.get("settings") or []), setting])

    old, new = target.sql(dialect), rebuilt.sql(dialect)
    statements = "; ".join(
        (
            f"DROP TABLE IF EXISTS {new}",
            f"CREATE TABLE {new} AS {old}",
            f"INSERT INTO {new} {query.sql(dialect, unsupported_level=ErrorLevel.RAISE)}",
            f"EXCHANGE TABLES {old} AND {new}",
            f"DROP TABLE {new}",
        )
    )
    head, tail = statements.split(" ", 1)
    return exp.Command(this=head, expression=" " + tail)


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


def _targets(dialect: str, supported: t.Collection[str]) -> bool:
    return dialect.lower() in supported


_FORMAT_FIELDS = {
    "Y": ("YEAR", 4),
    "m": ("MONTH", 2),
    "d": ("DAY", 2),
    "H": ("HOUR", 2),
    "M": ("MINUTE", 2),
    "S": ("SECOND", 2),
}


def _format_parts(format_: exp.Expr | None) -> list[tuple[str, str]] | None:
    """Split a ``strftime`` format into ``("field", code)`` and ``("text", literal)`` parts."""
    if not isinstance(format_, exp.Literal) or not format_.is_string:
        return None
    parts: list[tuple[str, str]] = []
    text = format_.name
    position = 0
    while position < len(text):
        char = text[position]
        if char != "%":
            parts.append(("text", char))
            position += 1
            continue
        code = text[position + 1 : position + 2]
        if code == "%":
            parts.append(("text", "%"))
        elif code in _FORMAT_FIELDS:
            parts.append(("field", code))
        else:
            return None
        position += 2
    return parts


def _concat(pieces: list[exp.Expr]) -> exp.Expr:
    result = pieces[0]
    for piece in pieces[1:]:
        result = exp.DPipe(this=result, expression=piece)
    return result


def _guard_operator_operand(node: exp.Expr, replacement: exp.Expr) -> exp.Expr:
    parent = node.parent
    if isinstance(replacement, exp.DPipe) and isinstance(parent, (exp.Binary, exp.Unary)):
        if not isinstance(parent, exp.DPipe):
            return exp.Paren(this=replacement)
    return replacement


def strftime_to_date_parts(expression: E, dialect: str = "postgres", copy: bool = True) -> E:
    """Rewrite ``strftime(d, '%Y%m%d')`` as a concatenation of ``EXTRACT`` parts for CedarDB.

    The PostgreSQL generator writes ``strftime`` as ``TO_CHAR(d, 'YYYYMMDD')``, which CedarDB
    rejects (``unsupported argument types (date, unknown) in call to to_char``). Each field of the
    format becomes a left-padded ``EXTRACT`` (``LPAD(CAST(EXTRACT(YEAR FROM d) AS TEXT), 4, '0')``) and
    the parts are joined with ``||``, so the text is ``YYYYMMDD`` for a date and the same digits for
    a timestamp. Supported codes are ``%Y %m %d %H %M %S`` and literal text; seconds drop the
    fraction. A format with any other code, or one that is not a string literal, is left alone.

    Apply it to the CedarDB profile only: PostgreSQL itself accepts ``TO_CHAR``. ``dialect`` is the
    dialect the SQL is written in (CedarDB speaks ``postgres``); any other dialect is returned
    unchanged.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect; only ``postgres`` is rewritten.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("postgres",)):
        return expression
    for node in list(expression.find_all(exp.TimeToStr)):
        parts = _format_parts(node.args.get("format"))
        if not parts:
            continue
        pieces: list[exp.Expr] = []
        for kind, value in parts:
            if kind == "text":
                pieces.append(exp.Literal.string(value))
                continue
            field, width = _FORMAT_FIELDS[value]
            part: exp.Expr = exp.Extract(this=exp.var(field), expression=node.this.copy())
            if field == "SECOND":
                part = exp.cast(exp.Floor(this=part), exp.DType.BIGINT)
            pieces.append(
                exp.Pad(
                    this=exp.cast(part, exp.DType.TEXT),
                    expression=exp.Literal.number(width),
                    fill_pattern=exp.Literal.string("0"),
                    is_left=True,
                )
            )
        node.replace(_guard_operator_operand(node, _concat(pieces)))
    return expression


def to_timestamp_text_to_cast(expression: E, dialect: str = "postgres", copy: bool = True) -> E:
    """Rewrite ``strptime(text, '%Y%m%d')`` as a ``CAST`` of reassembled ISO text for CedarDB.

    The PostgreSQL generator writes ``strptime`` as ``TO_TIMESTAMP(text, 'YYYYMMDD')``, which CedarDB
    rejects for text input. The format is read as fixed-width fields (``%Y`` four digits, the other
    codes two) and literal characters, so each field is cut out with ``SUBSTRING`` and the result is
    ``CAST(<yyyy>-<mm>-<dd>[ <hh>:<mi>[:<ss>]] AS TIMESTAMP)``. The formats must hold ``%Y``, ``%m`` and
    ``%d``, optionally followed by ``%H %M`` or ``%H %M %S``, each once and in that order; anything
    else is left alone. Text that is not a valid date makes the cast fail, as ``strptime`` does.

    Apply it to the CedarDB profile only; ``dialect`` is the dialect the SQL is written in and any
    dialect other than ``postgres`` is returned unchanged.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect; only ``postgres`` is rewritten.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("postgres",)):
        return expression
    layouts = ("Ymd", "YmdHM", "YmdHMS")
    for node in list(expression.find_all(exp.StrToTime)):
        parts = _format_parts(node.args.get("format"))
        if not parts or node.args.get("zone"):
            continue
        order = "".join(value for kind, value in parts if kind == "field")
        if order not in layouts:
            continue
        fields: dict[str, exp.Expr] = {}
        position = 1
        for kind, value in parts:
            if kind == "text":
                position += 1
                continue
            width = _FORMAT_FIELDS[value][1]
            fields[value] = exp.Substring(
                this=node.this.copy(),
                start=exp.Literal.number(position),
                length=exp.Literal.number(width),
            )
            position += width
        separators = {"m": "-", "d": "-", "H": " ", "M": ":", "S": ":"}
        pieces: list[exp.Expr] = [fields["Y"]]
        for code in order[1:]:
            pieces += [exp.Literal.string(separators[code]), fields[code]]
        node.replace(exp.cast(_concat(pieces), exp.DType.TIMESTAMP))
    return expression


def strptime_to_ntz_parse(expression: E, dialect: str = "spark", copy: bool = True) -> E:
    """Write ``strptime(text, format)`` as ``TO_TIMESTAMP_NTZ(text, format)`` for Spark.

    Spark's ``TO_TIMESTAMP`` parses in the session time zone, so a wall-clock time that a
    daylight-saving change skips is moved an hour, and a later cast to ``TIMESTAMP_NTZ`` keeps the
    moved time. ``TO_TIMESTAMP_NTZ`` reads the text as written, as ``strptime`` does, and a cast
    of its result to ``TIMESTAMP_NTZ`` is dropped. Invalid text is treated as ``TO_TIMESTAMP``
    treats it: an error in ANSI mode, otherwise NULL. ``try_strptime`` and a format with a time
    zone or offset (``%z``, ``%Z``) are left alone.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect; only ``spark`` is rewritten.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("spark",)):
        return expression
    generator = Dialect.get_or_raise("spark").generator()

    def parse(node: exp.Expr) -> exp.Expr:
        value = node.this if isinstance(node, exp.Cast) else None
        if isinstance(node, exp.Cast) and node.to.this == exp.DType.TIMESTAMPNTZ:
            if isinstance(value, exp.Anonymous) and value.name == "TO_TIMESTAMP_NTZ":
                return value
        if (
            not isinstance(node, exp.StrToTime)
            or node.args.get("safe")
            or node.args.get("zone")
            # an offset in the text makes the value an instant, which NTZ would not convert
            or re.search(r"(?<!%)(?:%%)*%[zZ]", node.text("format"))
        ):
            return node
        # the pattern as the Spark generator spells it, quotes included
        pattern = exp.Var(this=generator.format_time(node))
        return exp.Anonymous(this="TO_TIMESTAMP_NTZ", expressions=[node.this, pattern])

    return _replace_inner_first(expression, parse)


def _window_definition(select: exp.Select, window: exp.Window) -> exp.Window | None:
    alias = window.args.get("alias")
    if alias is None:
        return window
    for definition in select.args.get("windows") or []:
        if isinstance(definition.this, exp.Identifier) and definition.this.name == alias.name:
            return definition
    return None


def _is_running_frame(definition: exp.Window) -> bool:
    spec = definition.args.get("spec")
    return (
        definition.args.get("order") is not None
        and spec is not None
        and spec.args.get("kind") == "ROWS"
        and str(spec.args.get("start")).upper() == "UNBOUNDED"
        and spec.args.get("start_side") == "PRECEDING"
        and str(spec.args.get("end")).upper() == "CURRENT ROW"
        and not spec.args.get("end_side")
    )


def ignore_nulls_to_running_group_max(
    expression: E, dialect: str = "postgres", copy: bool = True
) -> E:
    """Rewrite ``LAST_VALUE(x IGNORE NULLS) OVER w`` as a running group maximum, with no array window.

    For CedarDB, which rejects the ``ARRAY_AGG`` window that ``ignore_nulls_to_array_agg`` writes, and
    for Doris, whose generator drops ``IGNORE NULLS`` without a word. Over a frame that grows from
    the partition start to the current row, ``COUNT(x) OVER w`` numbers the non-NULL values seen so
    far, so a row and the NULL rows after it share a group number, and the last non-NULL value is the
    one non-NULL value of its group: ``MAX(x) OVER (PARTITION BY <partition>, __lvN)``. A window
    function cannot read another window's result in the same ``SELECT``, so the ``SELECT`` is wrapped::

        SELECT ..., MAX(x) OVER (PARTITION BY g, __lv0) AS x
        FROM (SELECT *, COUNT(x) OVER (PARTITION BY g ORDER BY i ROWS BETWEEN UNBOUNDED PRECEDING
                                       AND CURRENT ROW) AS __lv0 FROM t WHERE ...) AS t

    The derived table keeps the source's name or alias, so qualified columns still resolve, and the
    ``WHERE`` moves inside it. Only windows ordered with ``ROWS BETWEEN UNBOUNDED PRECEDING AND
    CURRENT ROW`` qualify (a ``RANGE`` or default frame includes peers); other windows, and
    ``FIRST_VALUE``, are left alone, as is any ``SELECT`` with a join, ``GROUP BY``, ``HAVING``,
    ``DISTINCT`` or ``QUALIFY``, one that selects ``*`` or ``t.*`` (the counters would join the
    result), or whose source is neither a table nor an aliased derived table.
    ``x`` must be orderable by ``MAX``.
    A named window that nothing refers to afterwards is dropped.

    ``dialect`` is the write dialect; only ``postgres`` (CedarDB) and ``doris`` are rewritten.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("postgres", "doris")):
        return expression
    for select in list(expression.find_all(exp.Select)):
        _wrap_running_group_max(select)
    return expression


def _wrap_running_group_max(select: exp.Select) -> None:
    from_ = select.args.get("from_")
    table = from_.this if from_ is not None else None
    if (
        not isinstance(table, (exp.Table, exp.Subquery))
        or not table.alias_or_name
        or select.args.get("joins")
        or any(select.args.get(key) for key in ("group", "having", "distinct", "qualify"))
        or any(
            isinstance(item, exp.Star) or (isinstance(item, exp.Column) and item.is_star)
            for item in select.expressions
        )
    ):
        return
    counters: dict[tuple[str, str, str], str] = {}
    counter_windows: list[exp.Expr] = []
    for window in list(select.find_all(exp.Window)):
        ignoring = window.this
        if (
            window.find_ancestor(exp.Select) is not select
            or not isinstance(ignoring, exp.IgnoreNulls)
            or not isinstance(ignoring.this, exp.LastValue)
        ):
            continue
        definition = _window_definition(select, window)
        if definition is None or not _is_running_frame(definition):
            continue
        value = ignoring.this.this
        partition = definition.args.get("partition_by") or []
        key = (
            value.sql(),
            ",".join(p.sql() for p in partition),
            definition.args["order"].sql(),
        )
        if key not in counters:
            counters[key] = f"__lv{len(counters)}"
            running = definition.copy()
            running.set("this", exp.Count(this=value.copy()))
            counter_windows.append(exp.alias_(running, counters[key], copy=False))
        window.replace(
            exp.Window(
                this=exp.Max(this=value.copy()),
                partition_by=[p.copy() for p in partition] + [exp.column(counters[key])],
            )
        )
    if not counters:
        return
    inner = exp.Select(
        expressions=[exp.Star(), *counter_windows],
        from_=exp.From(this=table.pop()),
    )
    if select.args.get("where") is not None:
        inner.set("where", select.args["where"].pop())
    alias = table.args.get("alias")
    name = (alias and alias.this) or table.this
    select.set(
        "from_",
        exp.From(this=exp.Subquery(this=inner, alias=exp.TableAlias(this=name.copy()))),
    )
    used = {w.args["alias"].name for w in select.find_all(exp.Window) if w.args.get("alias")}
    kept = [
        w
        for w in select.args.get("windows") or []
        if isinstance(w.this, exp.Identifier) and w.this.name in used
    ]
    select.set("windows", kept or None)


def temporary_table_to_table(expression: E, dialect: str = "trino", copy: bool = True) -> E:
    """Rewrite ``CREATE TEMPORARY TABLE`` as ``CREATE TABLE`` for Trino and Presto, which have no temporary tables.

    ``CREATE TEMPORARY TABLE t AS ...`` is a syntax error on both engines. The table becomes an
    ordinary one, so the ``DROP TABLE t`` that ends the script is no longer optional: it is the
    only thing that removes the table, and a failed run leaves it behind for the next ``CREATE``.
    ``DROP TEMPORARY TABLE t`` loses its ``TEMPORARY`` for the same reason. Other statements are
    unchanged. ``dialect`` is the write dialect; only ``trino``, ``presto`` and ``athena`` are rewritten.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("trino", "presto", "athena")):
        return expression
    if isinstance(expression, exp.Create) and str(expression.args.get("kind")).upper() == "TABLE":
        properties = expression.args.get("properties")
        if properties is not None:
            kept = [p for p in properties.expressions if not isinstance(p, exp.TemporaryProperty)]
            if len(kept) != len(properties.expressions):
                properties.set("expressions", kept)
                if not kept:
                    expression.set("properties", None)
    elif isinstance(expression, exp.Drop):
        expression.set("temporary", None)
    return expression


_ISO_TIMESTAMP_TEXT = re.compile(r"^(\s*\d{4}-\d{2}-\d{2})[Tt](\d.*)$", re.DOTALL)


def _is_naive_timestamp(data_type: exp.DataType) -> bool:
    return data_type.this in (exp.DType.TIMESTAMP, exp.DType.DATETIME, exp.DType.TIMESTAMPNTZ)


def timestamp_text_iso_cast(
    expression: E,
    columns: t.Iterable[str] = (),
    dialect: str = "trino",
    copy: bool = True,
) -> E:
    """Rewrite a ``CAST`` of ISO text with a ``T`` separator to ``TIMESTAMP`` for Trino.

    DuckDB reads ``CAST('2014-04-21T08:41:01' AS TIMESTAMP)``; Trino requires a space and fails
    with ``Value cannot be cast to timestamp``. A string literal of the form ``YYYY-MM-DDThh...`` gets
    a space in place of the ``T``. For text read from a column, name the column in ``columns``
    (case-insensitive, qualifier ignored): the cast operand becomes ``REPLACE(<operand>, 'T', ' ')``,
    NULL staying NULL. Casts of other operands and to other types, ``TRY_CAST`` included, follow
    the same rule; a cast that already holds the replacement is left alone. The ``TIMESTAMP WITH
    TIME ZONE`` family is not touched. ``dialect`` is the write dialect; only ``trino`` is rewritten.

    Args:
        expression: the expression to rewrite.
        columns: text columns that hold ISO timestamps.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    named = {name.lower() for name in columns}
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("trino",)):
        return expression
    for cast in list(expression.find_all(exp.Cast, exp.TryCast)):
        if not _is_naive_timestamp(cast.to):
            continue
        operand = cast.this
        if isinstance(operand, exp.Literal) and operand.is_string:
            match = _ISO_TIMESTAMP_TEXT.match(operand.name)
            if match:
                operand.replace(exp.Literal.string(f"{match.group(1)} {match.group(2)}"))
            continue
        if isinstance(operand, exp.Replace):
            continue
        refs = [c.name.lower() for c in operand.find_all(exp.Column)]
        if refs and all(ref in named for ref in refs):
            operand.replace(
                exp.Replace(
                    this=operand.copy(),
                    expression=exp.Literal.string("T"),
                    replacement=exp.Literal.string(" "),
                )
            )
    return expression


def _leaf_selects(query: exp.Expr | None, *, positional_only: bool = False) -> list[exp.Select]:
    if isinstance(query, exp.Select):
        return [query]
    if isinstance(query, exp.SetOperation):
        if positional_only and query.args.get("by_name"):
            return []
        return _leaf_selects(query.this, positional_only=positional_only) + _leaf_selects(
            query.expression, positional_only=positional_only
        )
    if isinstance(query, (exp.Subquery, exp.Paren)):
        return _leaf_selects(query.this, positional_only=positional_only)
    return []


def _trino_insert_projection_width(items: t.Sequence[exp.Expr]) -> int | None:
    width = 0
    for item in items:
        value = item.unalias()
        if isinstance(item, exp.Aliases):
            width += len(item.expressions)
        elif value.is_star or isinstance(value, exp.Explode):
            return None
        else:
            width += 1
    return width


def _insert_projection_type(target_type: exp.DataType, dialect: str) -> exp.DataType:
    if dialect != "trino":
        return target_type
    bounded = ("VARCHAR(", "CHAR(")
    if target_type.sql(dialect).startswith(bounded):
        return exp.DataType.build("VARCHAR")
    projection_type = target_type.copy()
    for node in list(projection_type.find_all(exp.DataType)):
        if node is not projection_type and node.sql(dialect).startswith(bounded):
            node.replace(exp.DataType.build("VARCHAR"))
    return projection_type


def _cast_insert_source(query: exp.Expr, cast_types: t.Sequence[exp.DataType | None]) -> exp.Select:
    names = [f"_c{index}" for index in range(len(cast_types))]
    source = exp.Subquery(
        this=query,
        alias=exp.TableAlias(
            this=exp.to_identifier("_insert_source"),
            columns=[exp.to_identifier(name) for name in names],
        ),
    )
    values = (exp.column(name) for name in names)
    return exp.select(
        *(
            exp.Cast(this=value, to=data_type) if data_type is not None else value
            for value, data_type in zip(values, cast_types)
        ),
        copy=False,
    ).from_(source, copy=False)


def insert_select_cast_to_target(
    expression: E,
    columns: t.Mapping[str, t.Mapping[str, str]],
    dialect: str = "presto",
    copy: bool = True,
) -> E:
    """Cast each ``INSERT ... SELECT`` value to its target column type for Trino and Presto.

    The engines reject some implicit conversions on insert, such as ``bigint`` into ``varchar``
    on Trino and ``timestamp with time zone`` into ``timestamp`` on Presto. Both cast after
    set operations and source operations that can depend on output values, aliases or positions.
    On Trino, the projection converts bounded ``VARCHAR`` targets to unbounded
    ``VARCHAR`` so the store assignment enforces the length without silently truncating text.
    The target columns are the ``INSERT``'s own column list, or else the table's column order in
    ``columns``. Matching casts, bare ``NULL`` and wildcard projections outside wrapped sources
    are left alone. ``VALUES`` rows are not rewritten.

    Args:
        expression: the expression to rewrite.
        columns: table name (case-insensitive) to a mapping of column name to its SQL type, in table
            order (``{"DimDate": {"SK_DateID": "BIGINT", "DateValue": "DATE"}}``).
        dialect: the write dialect; only ``trino`` and ``presto`` are rewritten.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.

    Raises:
        ValueError: when the target table is not in ``columns``, a listed column is not one of its
            columns, an explicit positional select list has the wrong number of items, or a Trino
            source projection uses ``POSEXPLODE``, whose lowered element and ordinal do not match
            the source output positions.
    """
    if copy:
        expression = expression.copy()
    dialect = dialect.lower()
    if dialect not in ("presto", "trino") or not isinstance(expression, exp.Insert):
        return expression
    target = expression.this
    table = target.this if isinstance(target, exp.Schema) else target
    if not isinstance(table, exp.Table):
        return expression
    spec = next((c for n, c in columns.items() if n.lower() == table.name.lower()), None)
    if spec is None:
        raise ValueError(f"No columns given for table {table.name!r}")
    types = {name.lower(): type_ for name, type_ in spec.items()}
    if isinstance(target, exp.Schema) and target.expressions:
        names = [c.name.lower() for c in target.expressions]
    else:
        names = [name.lower() for name in spec]
    unknown = [n for n in names if n not in types]
    if unknown:
        raise ValueError(f"{table.name!r} has no columns {unknown}")
    query = expression.expression
    if query is None:
        return expression
    set_operation = isinstance(query.unnest(), exp.SetOperation)
    selects = _leaf_selects(query, positional_only=set_operation)
    if dialect == "trino" and any(
        item.find(exp.Posexplode)
        for select in (_leaf_selects(query) if set_operation else selects)
        for item in select.expressions
    ):
        raise ValueError("Trino INSERT target casts do not support POSEXPLODE output positions")
    cast_source = set_operation
    wrap = not isinstance(query, exp.Select) or any(
        query.args.get(key)
        for key in (
            "where",
            "group",
            "having",
            "qualify",
            "distinct",
            "order",
            "limit",
            "offset",
        )
    )
    data_types: list[exp.DataType] = []
    outer_casts: set[int] = set()
    for select in selects:
        items = select.expressions
        expands = False
        if dialect == "trino":
            width = _trino_insert_projection_width(items)
            expands = any(
                isinstance(item, exp.Aliases) or isinstance(item.unalias(), exp.Explode)
                for item in items
            )
        else:
            if any(isinstance(item.unalias(), exp.Star) for item in items):
                continue
            width = len(items)
        if width is not None and width != len(names):
            raise ValueError(
                f"INSERT into {table.name!r} has {len(names)} columns but the select gives {width}"
            )
        cast_source |= expands
        if set_operation or expands or width is None:
            continue
        if not data_types:
            data_types = [exp.DataType.build(types[name]) for name in names]
        for index, (item, data_type) in enumerate(zip(items, data_types)):
            value = item.unalias()
            projection_type = _insert_projection_type(data_type, dialect)
            if isinstance(value, exp.Null) or (
                isinstance(value, exp.Cast)
                and (
                    value.to == data_type
                    or (
                        dialect == "trino"
                        and value.to.sql(dialect)
                        in (data_type.sql(dialect), projection_type.sql(dialect))
                    )
                )
            ):
                continue
            if wrap:
                outer_casts.add(index)
            else:
                value.replace(exp.Cast(this=value.copy(), to=projection_type))
    if cast_source:
        expression.set(
            "expression",
            _cast_insert_source(
                query,
                [
                    _insert_projection_type(exp.DataType.build(types[name]), dialect)
                    for name in names
                ],
            ),
        )
    elif outer_casts:
        expression.set(
            "expression",
            _cast_insert_source(
                query,
                [
                    _insert_projection_type(data_type, dialect) if index in outer_casts else None
                    for index, data_type in enumerate(data_types)
                ],
            ),
        )
    return expression


def try_cast_to_cast(expression: E, dialect: str = "starrocks", copy: bool = True) -> E:
    """Rewrite ``TRY_CAST(x AS T)`` as ``CAST(x AS T)`` for StarRocks.

    A ``DECIMAL(p, s)`` target is also guarded: StarRocks's ``CAST`` returns a value with more
    than ``p - s`` whole digits instead of NULL, and a strict insert then rejects the row, so the
    result is NULL unless it is below ``10^(p - s)`` in magnitude.

    StarRocks has no ``TRY_CAST`` and its ``CAST`` already returns NULL for a value that does not
    convert, which is what ``TRY_CAST`` means, so the call changes name only. The generator writes
    the same ``CAST`` but reports ``TRY_CAST is unsupported``, which fails a strict render. Doris
    keeps ``TRY_CAST`` and is not rewritten. ``dialect`` is the write dialect; only ``starrocks``
    is rewritten.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("starrocks",)):
        return expression
    for node in reversed(list(expression.find_all(exp.TryCast))):
        replacement = _starrocks_try_cast(node.this, node.args["to"])
        if node is expression:
            return replacement  # type: ignore[return-value]
        node.replace(replacement)
    return expression


def _starrocks_try_cast(operand: exp.Expr, target: exp.DataType) -> exp.Expr:
    cast = exp.Cast(this=operand, to=target)
    if target.this != exp.DType.DECIMAL or not target.expressions:
        return cast
    precision, scale = [int(param.name) for param in target.expressions] + [0] * (
        2 - len(target.expressions)
    )
    fits = exp.LT(
        this=exp.Abs(this=cast.copy()),
        expression=exp.Literal.number("1" + "0" * (precision - scale)),
    )
    return exp.Case(ifs=[exp.If(this=fits, true=cast)])


_INTEGER_TARGETS = (
    exp.DType.TINYINT,
    exp.DType.SMALLINT,
    exp.DType.INT,
    exp.DType.BIGINT,
    exp.DType.INT128,
)


def unfold_scaled_integer_casts(
    expression: E,
    columns: t.Mapping[str, t.Mapping[str, str]],
    dialect: str = "doris",
    copy: bool = True,
) -> E:
    """Rewrite ``CAST(x * a AS BIGINT) * b`` as ``CAST(x * (a * b) AS BIGINT)`` for Doris.

    Doris plans the first form as ``CAST(x AS BIGINT) * (a * b)``, which drops the fraction of
    ``x`` before scaling it. The second form is planned as written. It is equal to the first only
    when ``x * a`` is a whole number, so it is applied only where ``x`` is a column whose type
    ``columns`` gives as ``DECIMAL(p, s)`` and ``a`` is a multiple of ``10^s``, both ``a`` and ``b``
    being positive integer literals. A column whose table or type is unknown is left alone. A
    narrower integer target becomes ``BIGINT``, so that the product has room.

    Args:
        expression: the expression to rewrite.
        columns: table name (case-insensitive) to its column types.
        dialect: the write dialect; only ``doris`` is rewritten.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("doris",)):
        return expression
    types = {
        table.lower(): {name.lower(): value for name, value in spec.items()}
        for table, spec in columns.items()
    }
    for product in reversed(list(expression.find_all(exp.Mul))):
        for cast, factor in (
            (product.this, product.expression),
            (product.expression, product.this),
        ):
            outer = _positive_integer(factor)
            if (
                outer is None
                or not isinstance(cast, exp.Cast)
                or cast.args["to"].this not in _INTEGER_TARGETS
                or not isinstance(cast.this, exp.Mul)
            ):
                continue
            column, inner = cast.this.this, _positive_integer(cast.this.expression)
            if inner is None:
                column, inner = cast.this.expression, _positive_integer(cast.this.this)
            if inner is None or not isinstance(column, exp.Column):
                continue
            scale = _declared_scale(column, types)
            if scale is None or inner % 10**scale:
                continue
            target = cast.args["to"].this
            replacement = exp.Cast(
                this=exp.Mul(this=column.copy(), expression=exp.Literal.number(inner * outer)),
                to=exp.DataType(
                    this=exp.DType.INT128 if target == exp.DType.INT128 else exp.DType.BIGINT
                ),
            )
            if product is expression:
                return replacement  # type: ignore[return-value]
            product.replace(replacement)
            break
    return expression


def _positive_integer(node: exp.Expr) -> int | None:
    if isinstance(node, exp.Literal) and not node.is_string and node.name.isdigit():
        return int(node.name) or None
    return None


def _declared_scale(column: exp.Column, types: dict[str, dict[str, str]]) -> int | None:
    select = column.find_ancestor(exp.Select)
    if select is None:
        return None
    if not column.table:
        clause: exp.Expr = column
        while clause.parent is not select:
            clause = t.cast(exp.Expr, clause.parent)
        # outside the select list, a bare name may be an output alias rather than the source column
        if clause.arg_key != "expressions" and any(
            isinstance(item, exp.Alias)
            and item.alias.lower() == column.name.lower()
            and not (
                isinstance(item.this, exp.Column) and item.this.name.lower() == column.name.lower()
            )
            for item in select.expressions
        ):
            return None
    declared = _source_type(select, column.table.lower(), column.name.lower(), types, ())
    if declared is None:
        return None
    data_type = exp.DataType.build(declared)
    if data_type.this != exp.DType.DECIMAL or not data_type.expressions:
        return None
    return int(data_type.expressions[1].name) if len(data_type.expressions) > 1 else 0


def _source_type(
    select: exp.Select,
    qualifier: str,
    name: str,
    types: dict[str, dict[str, str]],
    seen: tuple[int, ...],
) -> str | None:
    """The declared type of column ``name`` as ``select`` reads it, or ``None`` when in doubt.

    Follows a CTE or derived table only where it passes the column through unchanged, and a
    ``UNION`` only where every branch does; its type is the branch type with the most decimals.
    """
    if id(select) in seen:
        return None
    seen = (*seen, id(select))
    ctes: dict[str, exp.Expr] = {}
    scope: exp.Expr | None = select
    while scope is not None:
        with_ = scope.args.get("with_")
        for cte in with_.expressions if with_ is not None else []:
            ctes.setdefault(cte.alias.lower(), cte.this)
        scope = scope.parent
    from_ = select.args.get("from_")
    if from_ is None:
        return None
    sources = [from_.this, *(join.this for join in select.args.get("joins") or [])]
    if qualifier:
        sources = [source for source in sources if source.alias_or_name.lower() == qualifier]
    found: list[str] = []
    for source in sources:
        if isinstance(source, exp.Table) and not source.db and source.name.lower() in ctes:
            query = ctes[source.name.lower()]
        elif isinstance(source, exp.Subquery):
            query = source.this
        elif isinstance(source, exp.Table) and source.name.lower() in types:
            declared = types[source.name.lower()].get(name)
            if declared is not None:
                found.append(declared)
            continue
        else:
            return None
        if isinstance(query, exp.SetOperation):
            declared = _union_type(query, name, types, seen)
            if declared is None:
                return None
            found.append(declared)
            continue
        if not isinstance(query, exp.Select):
            return None
        for projection in query.expressions:
            if isinstance(projection, exp.Star):
                declared = _source_type(query, "", name, types, seen)
            elif projection.alias_or_name.lower() == name:
                declared = _projected_type(query, projection, types, seen)
                if declared is None:
                    return None
            else:
                continue
            if declared is not None:
                found.append(declared)
            break
    return found[0] if len(found) == 1 else None


def _projected_type(
    select: exp.Select,
    projection: exp.Expr,
    types: dict[str, dict[str, str]],
    seen: tuple[int, ...],
) -> str | None:
    value = projection.unalias()
    if not isinstance(value, exp.Column):
        return None
    return _source_type(select, value.table.lower(), value.name.lower(), types, seen)


def _union_type(
    query: exp.SetOperation,
    name: str,
    types: dict[str, dict[str, str]],
    seen: tuple[int, ...],
) -> str | None:
    branches: list[exp.Expr] = [query]
    while any(isinstance(branch, exp.SetOperation) for branch in branches):
        if any(branch.args.get("by_name") for branch in branches):
            return None
        branches = [
            side
            for branch in branches
            for side in (
                (branch.this, branch.expression)
                if isinstance(branch, exp.SetOperation)
                else (branch,)
            )
        ]
    if not all(isinstance(branch, exp.Select) and not branch.is_star for branch in branches):
        return None
    names = [projection.alias_or_name.lower() for projection in branches[0].expressions]
    if names.count(name) != 1:
        return None
    position = names.index(name)
    widest: tuple[int, str] | None = None
    unscaled: list[tuple[exp.DType, str]] = []
    for branch in t.cast("list[exp.Select]", branches):
        if position >= len(branch.expressions):
            return None
        declared = _projected_type(branch, branch.expressions[position], types, seen)
        scale = None if declared is None else _decimal_scale(exp.DataType.build(declared))
        if declared is None:
            return None
        if scale is None:
            unscaled.append((exp.DataType.build(declared).this, declared))
        elif widest is None or scale > widest[0]:
            widest = (scale, declared)
    # Types without a scale are only one type when every branch declares the same one.
    if unscaled:
        same = widest is None and len({kind for kind, _ in unscaled}) == 1
        return unscaled[0][1] if same else None
    return None if widest is None else widest[1]


def drop_window_nulls_ordering(expression: E, dialect: str = "starrocks", copy: bool = True) -> E:
    """Drop the ``NULLS FIRST``/``NULLS LAST`` ordering from window ``ORDER BY`` keys for StarRocks.

    DuckDB sorts NULLs last, so every parsed key carries ``NULLS LAST``; StarRocks sorts NULLs
    first and rejects the clause (the generator emulates it with ``CASE WHEN key IS NULL``, which a
    window ``ORDER BY`` also refuses). Each key of a window's ``ORDER BY`` is set to StarRocks's own
    NULL ordering (NULLs first ascending, last descending), so the plain key is written. This
    changes where NULLs sort, so it is correct only where the ordering columns are never NULL
    (the TPC-DI market-history key is not). ``ORDER BY`` outside a window is untouched.
    ``dialect`` is the write dialect; only ``starrocks`` is rewritten.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("starrocks",)):
        return expression
    for window in expression.find_all(exp.Window):
        order = window.args.get("order")
        for key in order.expressions if order is not None else []:
            if isinstance(key, exp.Ordered):
                key.set("nulls_first", not key.args.get("desc"))
    return expression


def update_alias_removal(expression: E, dialect: str = "starrocks", copy: bool = True) -> E:
    """Rewrite ``UPDATE t AS a SET ... WHERE a.x = ...`` without the alias, for StarRocks and Doris.

    Neither engine accepts an alias on the ``UPDATE`` target. The alias is dropped and every column
    qualified by it is qualified by the table name instead (``SET`` targets, ``WHERE``, ``FROM``
    joins and subqueries). An ``UPDATE`` with no alias is unchanged, and so is one where the alias
    is also the name of another source or the table name is used as one, since the references
    could then not be told apart. ``dialect`` is the write dialect; ``starrocks`` and ``doris`` are
    rewritten.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("starrocks", "doris")) or not isinstance(expression, exp.Update):
        return expression
    table = expression.this
    if not isinstance(table, exp.Table) or not table.alias:
        return expression
    alias = table.alias
    others = {
        source.alias_or_name.lower()
        for source in expression.find_all(exp.Table, exp.Subquery)
        if source is not table and source.alias_or_name
    }
    if alias.lower() in others or table.name.lower() in others:
        return expression
    for column in expression.find_all(exp.Column):
        if column.table.lower() == alias.lower():
            column.set("table", table.this.copy())
    table.set("alias", None)
    return expression


def _move_with_into_query(query: exp.Query, outer_with: exp.With, rewrite: str) -> None:
    inner_with = query.args.get("with_")
    if inner_with is not None:
        outer_names = {cte.alias_or_name.lower() for cte in outer_with.expressions}
        repeated = sorted(
            outer_names & {cte.alias_or_name.lower() for cte in inner_with.expressions}
        )
        if repeated:
            raise ValueError(
                f"{rewrite}: CTE names defined in both WITH clauses: " + ", ".join(repeated)
            )
        if inner_with.args.get("recursive"):
            outer_with.set("recursive", True)
        outer_with.set("expressions", outer_with.expressions + inner_with.expressions)
    query.set("with_", outer_with.pop())  # only after the refusal, which leaves both as they were


def insert_cte_inside_query(expression: E, dialect: str = "spark", copy: bool = True) -> exp.Expr:
    """Rewrite ``WITH ... INSERT INTO t SELECT ...`` as ``INSERT INTO t WITH ... SELECT ...`` for Spark.

    Sail (LakeSail) parses a ``WITH`` only before a query, so ``WITH c AS (...) INSERT INTO t ...``
    fails. The Spark generator always hoists a nested ``WITH`` back above the ``INSERT``, so the
    rewritten statement is returned as one ``Command`` written in ``dialect``, as
    ``create_or_replace_table_to_drop_create`` does: apply it last. A ``WITH`` on the ``INSERT``
    itself is merged into the query's own ``WITH``, which is ``RECURSIVE`` if either was. An ``INSERT`` without any ``WITH``, and any
    other statement, is unchanged. ``dialect`` is the write dialect; only ``spark`` is rewritten.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The statement as a ``Command``, or ``expression``.

    Raises:
        ValueError: the two ``WITH`` clauses define the same CTE name.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("spark",)) or not isinstance(expression, exp.Insert):
        return expression
    query = expression.expression
    outer_with = expression.args.get("with_")
    if not isinstance(query, (exp.Select, exp.SetOperation)) or (
        outer_with is None and query.args.get("with_") is None
    ):
        return expression
    if outer_with is not None:
        _move_with_into_query(query, outer_with, "insert_cte_inside_query")
        expression.set("with_", None)
    placeholder = "__bb_insert_query__"
    expression.set("expression", exp.var(placeholder))
    head = expression.sql(dialect)
    if head.count(placeholder) != 1:
        return expression
    statement = head.replace(placeholder, query.sql(dialect))
    keyword, rest = statement.split(" ", 1)
    return exp.Command(this=keyword, expression=f" {rest}")


_EMPTY_TEXT_TARGETS = exp.DataType.NUMERIC_TYPES | exp.DataType.TEMPORAL_TYPES


def try_cast_empty_to_null(
    expression: E,
    columns: t.Iterable[str] = (),
    dialect: str = "spark",
    copy: bool = True,
) -> E:
    """Make ``CAST('' AS <number, date or timestamp>)`` give NULL for Spark and LakeSail.

    DuckDB and classic Spark give NULL or an error depending on mode; Sail raises on an empty string
    in a numeric cast. A literal ``''`` becomes ``CAST(NULL AS T)``. For text read from a column,
    name the column in ``columns`` (case-insensitive, qualifier ignored): its cast becomes
    ``CAST(NULLIF(col, '') AS T)``. Only plain ``CAST`` to a numeric, date or time type is
    rewritten (``TRY_CAST`` is already NULL on bad input), and a cast whose operand is already a
    ``NULLIF`` is left alone. ``dialect`` is the write dialect; only ``spark`` is rewritten.

    Args:
        expression: the expression to rewrite.
        columns: text columns that may hold an empty string.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    named = {name.lower() for name in columns}
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("spark",)):
        return expression
    for cast in list(expression.find_all(exp.Cast)):
        if isinstance(cast, exp.TryCast) or cast.to.this not in _EMPTY_TEXT_TARGETS:
            continue
        operand = cast.this
        if isinstance(operand, exp.Literal) and operand.is_string and operand.name == "":
            operand.replace(exp.null())
        elif isinstance(operand, exp.Column) and operand.name.lower() in named:
            operand.replace(exp.Nullif(this=operand.copy(), expression=exp.Literal.string("")))
    return expression


def temporary_view_names(statements: t.Iterable[exp.Expr]) -> set[str]:
    """Names (lower case) that ``CREATE TEMPORARY TABLE`` or ``CREATE TEMPORARY VIEW`` statements create.

    Spark writes a temporary table as a temporary view, so these are the names ``drop_temporary_view``
    must rewrite; collect them from a script before rewriting its ``DROP`` statements.
    """
    names: set[str] = set()
    for statement in statements:
        if not isinstance(statement, exp.Create) or str(statement.args.get("kind")).upper() not in (
            "TABLE",
            "VIEW",
        ):
            continue
        properties = statement.args.get("properties")
        if properties is not None and any(
            isinstance(p, exp.TemporaryProperty) for p in properties.expressions
        ):
            target = statement.this
            target = target.this if isinstance(target, exp.Schema) else target
            if isinstance(target, exp.Table):
                names.add(target.name.lower())
    return names


def drop_temporary_view(
    expression: E,
    temporary_views: t.Collection[str],
    dialect: str = "spark",
    copy: bool = True,
) -> E:
    """Rewrite ``DROP TABLE v`` as ``DROP VIEW v`` where ``v`` was created as a temporary view, for Spark.

    The Spark generator writes ``CREATE TEMPORARY TABLE v AS ...`` as ``CREATE TEMPORARY VIEW``, and
    Spark and Sail refuse ``DROP TABLE`` on a view. ``temporary_views`` holds the names the script
    created (see ``temporary_view_names``, case-insensitive); a ``DROP TABLE`` that names any other table, and
    every other statement, is unchanged. ``dialect`` is the write dialect; only ``spark`` is rewritten.

    Args:
        expression: the expression to rewrite.
        temporary_views: names created as temporary views.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    names = {name.lower() for name in temporary_views}
    if copy:
        expression = expression.copy()
    if (
        _targets(dialect, ("spark",))
        and isinstance(expression, exp.Drop)
        and str(expression.args.get("kind")).upper() == "TABLE"
        and expression.args.get("tables")
        and all(table.name.lower() in names for table in expression.args["tables"])
    ):
        expression.set("kind", "VIEW")
    return expression


def statement_timestamp_naive(expression: E, dialect: str = "trino", copy: bool = True) -> E:
    """Cast ``CURRENT_TIMESTAMP`` to a timestamp without time zone for Trino and Presto.

    ``CURRENT_TIMESTAMP`` is ``timestamp with time zone`` on both engines, and an ``INSERT`` of it
    into a ``TIMESTAMP`` column (``DImessages.MessageDateAndTime``) is rejected. Each call becomes
    ``CAST(CURRENT_TIMESTAMP AS TIMESTAMP)``, the session-zone wall-clock time of the statement. A call
    already inside a cast to ``TIMESTAMP`` is unchanged. This alters the audit SQL's text, so a caller
    adopts it only with the owner's approval. ``dialect`` is the write dialect; only ``trino``
    and ``presto`` are rewritten.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("trino", "presto")):
        return expression
    for node in list(expression.find_all(exp.CurrentTimestamp)):
        parent = node.parent
        if isinstance(parent, exp.Cast) and _is_naive_timestamp(parent.to):
            continue
        node.replace(exp.Cast(this=node.copy(), to=exp.DataType.build("TIMESTAMP")))
    return expression


_ISO_DATE_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


def cast_compared_dates(
    expression: E,
    columns: t.Iterable[str],
    dialect: str = "trino",
    copy: bool = True,
) -> E:
    """Cast the ISO date literal that a named date column is compared with, for Trino.

    DuckDB compares ``DATE = '9999-12-31'`` by reading the text as a date; Trino has no common type
    for ``date`` and ``varchar(10)`` and fails. In a comparison (``=``, ``<>``, ``<``, ``<=``, ``>``,
    ``>=``) or a ``BETWEEN`` of a column in ``columns`` (case-insensitive, qualifier ignored) with a
    string literal of the form ``YYYY-MM-DD``, the literal becomes ``CAST('...' AS DATE)``. Other
    literals, columns and comparisons are untouched. This alters the audit SQL's text, so a caller
    adopts it only with the owner's approval. ``dialect`` is the write dialect; only ``trino`` is
    rewritten.

    Args:
        expression: the expression to rewrite.
        columns: date columns that the audit compares with text.
        dialect: the write dialect.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    named = {name.lower() for name in columns}
    if copy:
        expression = expression.copy()
    if not _targets(dialect, ("trino",)):
        return expression

    def is_named(node: exp.Expr | None) -> bool:
        return isinstance(node, exp.Column) and node.name.lower() in named

    def is_iso_date(node: exp.Expr | None) -> bool:
        return (
            isinstance(node, exp.Literal)
            and node.is_string
            and bool(_ISO_DATE_TEXT.match(node.name))
        )

    def to_date(literal: exp.Expr) -> None:
        literal.replace(exp.Cast(this=literal.copy(), to=exp.DataType.build("DATE")))

    for comparison in list(expression.find_all(*_DATE_COMPARISONS)):
        for column, other in (
            (comparison.this, comparison.expression),
            (comparison.expression, comparison.this),
        ):
            if is_named(column) and is_iso_date(other):
                to_date(other)
                break
    for between in list(expression.find_all(exp.Between)):
        if is_named(between.this):
            for bound in (between.args.get("low"), between.args.get("high")):
                if bound is not None and is_iso_date(bound):
                    to_date(bound)
    return expression


def firebolt_functions(
    expression: E,
    copy: bool = True,
    columns: t.Mapping[str, t.Mapping[str, str]] | None = None,
) -> E:
    """Write the calls the ``postgres`` dialect gets wrong for Firebolt, which has no dialect.

    ``REGEXP_EXTRACT`` takes the flags before the group and returns NULL where DuckDB returns an
    empty string; ``TRY_CAST`` is native, though ``postgres`` refuses to write it; and ``arg_max`` and
    ``arg_min`` are ``MAX_BY`` and ``MIN_BY``. It also parenthesises a negated predicate, which
    Firebolt otherwise reads as ``(NOT x) IN ...``, and casts to ``INT`` where ``SMALLINT`` or
    ``TINYINT`` was asked, types it does not have; a ``TRY_CAST`` to either stays NULL outside its
    range, while a ``CAST`` no longer errors there.

    Firebolt also refuses arithmetic and comparisons between decimals of different precision or
    scale. With ``columns``, a ``*`` or comparison whose operands are all known decimals casts them
    to ``DECIMAL(38, s)``, and a ``/`` casts them to ``DOUBLE PRECISION``, which DuckDB divides in.
    A ``*`` or comparison whose values need more than 38 digits that way is left alone.

    Run it after the other rules, but before ``create_or_replace_table_to_drop_create``, whose
    result no rule can read.

    ``TRY_CAST`` keeps Firebolt's own reading of text, which agrees with DuckDB on numbers within
    the type's scale and on names. It differs on others: more decimal places than the type holds
    are NULL where DuckDB rounds, and ``.`` or ``-`` cast to ``DECIMAL`` is 0.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.
        columns: table name (case-insensitive) to its column types.

    Returns:
        The rewritten expression.
    """

    def regexp_extract(node: exp.Expr) -> exp.Expr:
        if not isinstance(node, exp.RegexpExtract) or not _plain_regexp_extract(node):
            return node
        subject = node.this
        call = exp.Anonymous(
            this="REGEXP_EXTRACT",
            expressions=[
                subject,
                node.expression,
                exp.Literal.string(""),
                node.args.get("group") or exp.Literal.number(0),
            ],
        )
        return exp.Case(
            ifs=[
                exp.If(
                    this=exp.Not(this=exp.Is(this=subject.copy(), expression=exp.Null())),
                    true=exp.Coalesce(this=call, expressions=[exp.Literal.string("")]),
                )
            ]
        )

    narrow = {exp.DType.SMALLINT: (-32768, 32767), exp.DType.TINYINT: (-128, 127)}

    def firebolt_grammar(node: exp.Expr) -> exp.Expr:
        # Firebolt binds NOT tighter than IN, LIKE, BETWEEN and comparisons, though not than IS.
        if isinstance(node, exp.Not) and not isinstance(
            node.this, (exp.Column, exp.Literal, exp.Paren, exp.Is)
        ):
            node.set("this", exp.Paren(this=node.this))
        elif isinstance(node, exp.TryCast) and node.to.this in narrow:
            # NULL out of the asked type's range, as the narrow TRY_CAST would be
            low, high = narrow[node.to.this]
            widened = exp.TryCast(this=node.this, to=exp.DataType.build("INT"))
            within = exp.Between(
                this=widened.copy(),
                low=exp.Literal.number(low),
                high=exp.Literal.number(high),
            )
            return exp.Case(ifs=[exp.If(this=within, true=widened)])
        elif (
            isinstance(node, exp.DataType)
            and node.this in narrow
            and not isinstance(node.parent, exp.TryCast)
        ):
            return exp.DataType.build("INT")
        return node

    if copy:
        expression = expression.copy()
    if columns is not None:
        _align_decimals(expression, columns)
    expression = _replace_inner_first(expression, firebolt_grammar)
    expression = _arg_extreme_calls(expression, "MAX_BY", "MIN_BY")
    expression = _replace_inner_first(expression, regexp_extract)
    return _replace_inner_first(expression, lambda node: _verbatim_try_cast(node, "postgres"))


def _align_decimals(expression: exp.Expr, columns: t.Mapping[str, t.Mapping[str, str]]) -> None:
    """Give the operands of each ``*``, ``/`` and comparison between decimals one type."""
    types = {
        table.lower(): {name.lower(): value for name, value in spec.items()}
        for table, spec in columns.items()
    }
    products: dict[int, tuple[int, int]] = {}

    def declared(node: exp.Expr) -> tuple[int, int] | None:
        if id(node) in products:
            return products[id(node)]
        if isinstance(node, exp.Paren):
            return declared(node.this)
        data_type = None
        if isinstance(node, exp.Cast):
            data_type = node.to
        elif isinstance(node, exp.Column):
            select = node.find_ancestor(exp.Select)
            if select is not None:
                name = _source_type(select, node.table.lower(), node.name.lower(), types, ())
                data_type = None if name is None else exp.DataType.build(name)
        if data_type is None or data_type.this != exp.DType.DECIMAL or not data_type.expressions:
            return None
        sizes = [int(size.name) for size in data_type.expressions]
        return sizes[0], sizes[1] if len(sizes) > 1 else 0

    comparisons = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
    for node in reversed(list(expression.walk())):
        if not isinstance(node, (exp.Mul, exp.Div, *comparisons)):
            continue
        left, right = declared(node.this), declared(node.expression)
        if left is None or right is None:
            continue
        scale = max(left[1], right[1])
        whole = (left[0] - left[1], right[0] - right[1])
        target = f"DECIMAL(38, {scale})"
        if isinstance(node, exp.Div):
            target = "DOUBLE"
        elif isinstance(node, exp.Mul):
            # a product too wide for 38 digits is left for the engine to refuse
            precision = sum(whole) + 2 * scale
            if precision > 38:
                continue
            products[id(node)] = (precision, 2 * scale)
        elif left == right or max(whole) + scale > 38:
            continue
        for key in ("this", "expression"):
            # ``exp.cast`` keeps an existing cast of the same base type, whatever its size
            node.set(key, exp.Cast(this=node.args[key], to=exp.DataType.build(target)))


def databend_functions(expression: E, copy: bool = True) -> E:
    """Write the calls the ``snowflake`` dialect gets wrong for Databend, which has no dialect.

    Databend has ``ARG_MAX`` and ``ARG_MIN`` but not ``MAX_BY`` and ``MIN_BY``, ``LOCATE`` but not
    ``CHARINDEX``, and a ``REGEXP_EXTRACT(value, pattern, group)``, returning an empty string as
    DuckDB does, but no ``REGEXP_SUBSTR`` with a group. Its timestamp type is ``TIMESTAMP``, not
    ``TIMESTAMPNTZ``. An ``INTERVAL`` added or subtracted is parenthesised: Databend otherwise
    reads a following ``AND`` or ``OR`` as part of it. ``TRY_CAST`` is native, though ``snowflake``
    writes ``CAST`` for an operand it cannot tell is text. Run it last: it leaves calls other rules
    cannot read. Its reading of text differs from DuckDB's on the edges: ``1e`` is 1, and a value
    that rounds past the precision is returned instead of NULL.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """

    def calls(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Interval) and isinstance(node.parent, (exp.Add, exp.Sub)):
            return exp.Paren(this=node.copy())
        if isinstance(node, exp.StrPosition) and not node.args.get("occurrence"):
            arguments = [node.args["substr"], node.this]
            if node.args.get("position"):
                arguments.append(node.args["position"])
            return exp.Anonymous(this="LOCATE", expressions=arguments)
        if isinstance(node, exp.DataType) and node.this in (
            exp.DType.TIMESTAMP,
            exp.DType.TIMESTAMPNTZ,
        ):
            # ``snowflake`` writes TIMESTAMPNTZ, which Databend does not have.
            return exp.DataType(this=exp.DType.USERDEFINED, kind="TIMESTAMP")
        if isinstance(node, exp.RegexpExtract) and _plain_regexp_extract(node):
            group = node.args.get("group") or exp.Literal.number(0)
            return exp.Anonymous(
                this="REGEXP_EXTRACT", expressions=[node.this, node.expression, group]
            )
        return node

    if copy:
        expression = expression.copy()
    expression = _arg_extreme_calls(expression, "ARG_MAX", "ARG_MIN")
    expression = _replace_inner_first(expression, calls)
    # the base type names, which keep ranges ``snowflake`` would widen or narrow
    return _replace_inner_first(expression, lambda node: _verbatim_try_cast(node, ""))


def _replace_inner_first(expression: E, rewrite: t.Callable[[exp.Expr], exp.Expr]) -> E:
    """Apply ``rewrite`` to every node, a call's arguments before the call.

    ``transform`` does not look inside a node it has replaced, so a nested call would be missed.
    """
    for node in reversed(list(expression.walk())):
        replacement = rewrite(node)
        if replacement is node:
            continue
        if node is expression:
            expression = t.cast(E, replacement)
        else:
            node.replace(replacement)
    return expression


def _verbatim_try_cast(node: exp.Expr, type_dialect: str) -> exp.Expr:
    """``TRY_CAST(x AS type)`` as written, for an engine reached through another one's dialect."""
    if not isinstance(node, exp.TryCast) or node.args.get("format"):
        return node
    # An alias is the one node the generator writes as ``x AS <text>``.
    typed = exp.Alias(this=node.this, alias=exp.Var(this=node.to.sql(type_dialect)))
    return exp.Anonymous(this="TRY_CAST", expressions=[typed])


def _plain_regexp_extract(node: exp.RegexpExtract) -> bool:
    """Whether the call has only a value, a pattern and a group."""
    return not node.args.get("parameters") and all(
        node.args.get(key) is None or node.args[key].sql() == "1"
        for key in ("position", "occurrence")
    )


def _arg_extreme_calls(expression: E, maximum: str, minimum: str) -> E:
    """Name ``arg_max``/``arg_min`` as ``maximum``/``minimum``, skipping rows as DuckDB does.

    DuckDB ignores a row whose value is NULL, so the ordering key is NULL there too. A ``FILTER``
    condition moves into the key the same way.
    """

    def call(node: exp.Expr) -> exp.Expr:
        condition = None
        extreme = node
        if isinstance(node, exp.Filter):
            extreme = node.this
            condition = node.expression.this
        elif isinstance(node.parent, exp.Filter) and node.arg_key == "this":
            return node  # rewritten with its condition, at the FILTER
        if (
            not isinstance(extreme, (exp.ArgMax, exp.ArgMin))
            or extreme.args.get("count")
            # ``arg_max_null`` keeps NULL values, which this form would skip
            or extreme.args.get("include_nulls")
        ):
            return node
        value = extreme.this
        operand = value.copy()
        if not isinstance(operand, (exp.Column, exp.Literal, exp.Paren)):  # and/or are funcs too
            operand = exp.Paren(this=operand)  # ``NOT a OR b IS NULL`` would read otherwise
        counted: exp.Expr = exp.Not(this=exp.Is(this=operand, expression=exp.Null()))
        if condition is not None:
            counted = exp.and_(counted, condition, copy=False)
        key = exp.Case(ifs=[exp.If(this=counted, true=extreme.expression)])
        name = maximum if isinstance(extreme, exp.ArgMax) else minimum
        return exp.Anonymous(this=name, expressions=[value, key])

    return _replace_inner_first(expression, call)


def materialize_filtered_source(
    expression: E,
    dialect: str = "spark",
    tables: t.Collection[str] = (),
    table_format: str | None = None,
    copy: bool = True,
) -> exp.Expr:
    """Store the rows an ``INSERT`` filters from a listed table before it casts them.

    Sail evaluates a projection's casts on rows the ``WHERE`` removes, so an ``INSERT`` that casts
    text of one record type fails on the others. For every ``SELECT`` that is the query of the
    ``INSERT`` or the body of one of its CTEs, reads one listed table without joins and casts in its
    projection, the conjuncts of its ``WHERE`` that use only that table's columns, hold no subquery
    and call no function that could answer differently the second time are stored first, and the ``SELECT`` reads the stored rows. Its ``WHERE`` is kept.

    The result is ``CREATE TABLE ... AS SELECT``, the ``INSERT`` with its
    CTEs placed as :func:`insert_cte_inside_query` places them, and a final ``DROP TABLE``,
    returned as one ``Command`` separated by ``;``. Apply it before ``insert_cte_inside_query``,
    which leaves a ``Command`` alone, and after every other rewrite; stop at the first statement
    that fails. A table a failed run leaves is not dropped: the next ``CREATE TABLE`` fails on it
    until someone has looked. Statements that do not qualify are returned unchanged.

    Args:
        expression: the expression to rewrite.
        dialect: the write dialect; only ``spark`` is rewritten.
        tables: the source tables whose filtered rows are stored.
        table_format: the ``USING`` format of the stored tables.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The statements as one expression, or ``expression``.

    Raises:
        ValueError: the statement already names a table the rewrite would create.
    """
    if not _targets(dialect, ("spark",)) or not isinstance(expression, exp.Insert):
        return expression

    listed = {name.lower() for name in tables}
    listed -= {cte.alias_or_name.lower() for cte in expression.find_all(exp.CTE)}
    statement = expression.copy() if copy else expression
    stored: dict[tuple[str, str], exp.Table] = {}
    creates: list[exp.Create] = []
    used = {table.name.lower() for table in statement.find_all(exp.Table)}

    for select in list(statement.find_all(exp.Select)):
        source, condition = _storable_filter(statement, select, listed, dialect)
        if source is None:
            continue
        key = (source.name.lower(), condition.sql(dialect))
        if key not in stored:
            count = sum(1 for name, _ in stored if name == key[0])
            suffix = f"_{count + 1}" if count else ""
            name = f"__bb_filtered_{key[0]}{suffix}"
            if name in used:
                raise ValueError(
                    f"materialize_filtered_source: the statement already reads {name!r}"
                )
            used.add(name)
            stored[key] = exp.to_table(name)
            unaliased = source.copy()
            unaliased.set("alias", None)
            properties = None
            if table_format:
                file_format = exp.FileFormatProperty(this=exp.var(table_format.upper()))
                properties = exp.Properties(expressions=[file_format])
            creates.append(
                exp.Create(
                    this=stored[key].copy(),
                    kind="TABLE",
                    properties=properties,
                    expression=exp.select("*").from_(unaliased).where(condition),
                )
            )
        replacement = stored[key].copy()
        replacement.set(
            "alias",
            source.args.get("alias") or exp.TableAlias(this=source.this.copy()),
        )
        source.replace(replacement)

    if not creates:
        return expression

    statements = []
    for create in creates:
        # no DROP first: it could destroy a table this statement never created
        statements.append(create.sql(dialect))
    statements.append(insert_cte_inside_query(statement, dialect).sql(dialect))
    statements += [
        exp.Drop(tables=[create.this.copy()], kind="TABLE").sql(dialect) for create in creates
    ]
    head, tail = "; ".join(statements).split(" ", 1)
    return exp.Command(this=head, expression=" " + tail)


_STABLE_FUNCTIONS = (
    exp.Connector,
    exp.Coalesce,
    exp.Length,
    exp.Lower,
    exp.Substring,
    exp.Trim,
    exp.Upper,
)


def _storable_filter(
    statement: exp.Insert, select: exp.Select, listed: set[str], dialect: str
) -> tuple[exp.Table | None, exp.Expr]:
    nothing = (None, exp.true())
    if not (isinstance(select.parent, exp.CTE) or select is statement.expression):
        return nothing
    source = select.args.get("from_") and select.args["from_"].this
    where = select.args.get("where")
    if (
        not isinstance(source, exp.Table)
        or source.name.lower() not in listed
        or source.args.get("db")
        or (source.args.get("alias") and source.args["alias"].columns)
        or select.args.get("joins")
        or select.args.get("laterals")
        or where is None
        or not any(projection.find(exp.Cast) for projection in select.expressions)
    ):
        return nothing

    qualifiers = {"", source.alias_or_name.lower()}
    conditions = []
    for conjunct in _conjuncts(where.this):
        # a function such as CURRENT_TIMESTAMP could answer differently in the second statement
        unstable = any(
            not isinstance(node, _STABLE_FUNCTIONS) for node in conjunct.find_all(exp.Func)
        )
        if (
            unstable
            or conjunct.find(exp.Query)
            or not all(
                column.table.lower() in qualifiers for column in conjunct.find_all(exp.Column)
            )
        ):
            continue
        conjunct = conjunct.copy()
        for column in conjunct.find_all(exp.Column):
            column.set("table", None)
        conditions.append(conjunct)

    if not conditions:
        return nothing
    return source, exp.and_(*conditions, dialect=dialect)


_REPEATABLE_FUNCTIONS = (
    *_STABLE_FUNCTIONS,
    exp.Case,
    exp.If,
    exp.Cast,
    exp.Min,
    exp.Max,
    exp.Count,
)
_UNREPEATABLE_NODES = (
    exp.Window,
    exp.Limit,
    exp.Offset,
    exp.Fetch,
    exp.TableSample,
    exp.Lateral,
    exp.Unnest,
    exp.Pivot,
    exp.With,
)


def _is_plain_table(node: exp.Expr | None) -> TypeGuard[exp.Table]:
    if not isinstance(node, exp.Table) or not isinstance(node.this, exp.Identifier):
        return False
    alias = node.args.get("alias")
    return not (alias and alias.columns) and not any(
        value for key, value in node.args.items() if key not in _PLAIN_TABLE_ARGS
    )


def _plain_sources(select: exp.Select) -> dict[str, str] | None:
    """Alias to table name for the ``FROM`` and joins, ``None`` unless all are plain and distinct."""
    from_ = select.args.get("from_")
    nodes = [from_.this] if from_ else []
    nodes += [join.this for join in select.args.get("joins") or []]
    sources = {}
    for node in nodes:
        if not _is_plain_table(node) or node.db or node.alias_or_name.lower() in sources:
            return None
        sources[node.alias_or_name.lower()] = node.name.lower()
    return sources


def _output_names(
    source: str,
    ctes: t.Mapping[str, exp.CTE],
    tables: t.Mapping[str, t.Mapping[str, str]],
) -> set[str]:
    """The column names of a declared table or of an already validated ``WITH`` entry."""
    if source not in ctes:
        return {name.lower() for name in tables[source]}
    select = t.cast(exp.Select, ctes[source].this)
    names: set[str] = set()
    for projection in select.expressions:
        if not projection.is_star:
            names.add(projection.alias_or_name.lower())
            continue
        qualifier = projection.table.lower() if isinstance(projection, exp.Column) else ""
        for alias, name in (_plain_sources(select) or {}).items():
            if qualifier in ("", alias):
                names |= _output_names(name, ctes, tables)
    return names


def _is_repeatable_source(
    name: str,
    ctes: t.Mapping[str, exp.CTE],
    tables: t.Mapping[str, t.Mapping[str, str]],
) -> bool:
    """Whether reading the ``WITH`` entry ``name`` twice in one statement must give the same rows.

    Every table it reads is a declared table or an earlier entry, and every column resolves in one.
    """
    body = ctes[name].this
    if ctes[name].args["alias"].columns or not isinstance(body, exp.Select):
        return False
    order = list(ctes)
    for node in body.walk():
        if isinstance(node, _UNREPEATABLE_NODES):
            return False
        if isinstance(node, exp.Func) and not isinstance(node, _REPEATABLE_FUNCTIONS):
            return False
        if isinstance(node, exp.Distinct) and node.args.get("on"):
            return False
        if isinstance(node, exp.Star) and any(node.args.values()):
            return False
        if isinstance(node, exp.Table) and not isinstance(node.parent, (exp.From, exp.Join)):
            return False
        if isinstance(node, exp.Select):
            sources = _plain_sources(node)
            if sources is None:
                return False
            for source in sources.values():
                if source not in ctes:
                    if source not in tables:
                        return False
                elif order.index(source) >= order.index(name) or not _is_repeatable_source(
                    source, ctes, tables
                ):
                    return False
        if isinstance(node, exp.Column):
            select = node.find_ancestor(exp.Select)
            sources = (_plain_sources(select) if select else None) or {}
            qualifier = node.table.lower() or (next(iter(sources)) if len(sources) == 1 else "")
            if node.db or qualifier not in sources:
                return False
            if not node.is_star and node.name.lower() not in _output_names(
                sources[qualifier], ctes, tables
            ):
                return False
    return True


def _declared_type(spec: t.Mapping[str, str], column: str) -> str | None:
    return next((value for name, value in spec.items() if name.lower() == column), None)


def _traced_type(
    source: str,
    column: str,
    ctes: t.Mapping[str, exp.CTE],
    tables: t.Mapping[str, t.Mapping[str, str]],
) -> str | None:
    """The declared type of ``column`` of a validated source, or ``None`` when in doubt.

    Follows columns passed through by name, alias, ``MIN``, ``MAX`` or a ``*`` over a declared table.
    """
    if source not in ctes:
        return _declared_type(tables[source], column)
    select = t.cast(exp.Select, ctes[source].this)
    sources = _plain_sources(select) or {}
    found: list[str | None] = []
    for projection in select.expressions:
        value = projection.unalias()
        if projection.is_star:
            qualifier = value.table.lower() if isinstance(value, exp.Column) else ""
            for alias, name in sources.items():
                if qualifier in ("", alias):
                    if name in ctes:
                        return None
                    declared = _declared_type(tables[name], column)
                    if declared is not None:
                        found.append(declared)
        elif projection.alias_or_name.lower() == column:
            if isinstance(value, (exp.Min, exp.Max)) and not value.expressions:
                value = value.this
            if not isinstance(value, exp.Column):
                return None
            qualifier = value.table.lower() or next(iter(sources))
            found.append(_traced_type(sources[qualifier], value.name.lower(), ctes, tables))
    return found[0] if len(found) == 1 else None


def _column_of(node: exp.Expr, alias: str) -> TypeGuard[exp.Column]:
    return (
        isinstance(node, exp.Column)
        and isinstance(node.this, exp.Identifier)
        and not node.db
        and node.table.lower() == alias
    )


def _range_lookup_keys(
    join: exp.Join,
    probe: str,
    dimension: str,
    probe_type: t.Callable[[str], str | None],
    dimension_types: t.Mapping[str, str],
) -> tuple[list[exp.Expr], list[tuple[exp.Expr, str, int]]] | None:
    """The probe expressions of a typed ``[lower, upper)`` lookup join, and each condition with the
    name and index of its probe operand; ``None`` for any other join."""
    on = join.args.get("on")
    if on is None or join.side or join.kind not in ("", "INNER"):
        return None
    keys: list[exp.Expr] = []
    conditions: list[tuple[exp.Expr, str, int]] = []
    bounds: dict[type[exp.Expr], exp.Expr] = {}
    equalities = 0
    mirrored: dict[type[exp.Expr], type[exp.Expr]] = {
        exp.EQ: exp.EQ,
        exp.GTE: exp.LTE,
        exp.LT: exp.GT,
        exp.LTE: exp.GTE,
        exp.GT: exp.LT,
    }
    for conjunct in _conjuncts(on):
        operator = type(conjunct)
        if operator not in mirrored:
            return None
        mine, other, side = conjunct.this, conjunct.expression, "this"
        if _column_of(mine, dimension):
            mine, other, operator, side = other, mine, mirrored[operator], "expression"
        if not _column_of(other, dimension):
            return None
        declared = _declared_type(dimension_types, other.name.lower())
        if declared is None:
            return None
        theirs = exp.DataType.build(declared, udt=True)
        if operator is exp.EQ and _column_of(mine, probe):
            declared = probe_type(mine.name.lower())
            ours = None if declared is None else exp.DataType.build(declared, udt=True)
            if ours is None or not any(
                ours.this in family and theirs.this in family
                for family in (exp.DataType.TEXT_TYPES, exp.DataType.INTEGER_TYPES)
            ):
                return None
            equalities += 1
        elif (
            operator in (exp.GTE, exp.LT)
            and operator not in bounds
            and theirs.this == exp.DType.DATE
            and type(mine) is exp.Cast
            and mine.to.this == exp.DType.DATE
            and _column_of(mine.this, probe)
        ):
            declared = probe_type(mine.this.name.lower())
            ours = None if declared is None else exp.DataType.build(declared, udt=True)
            if ours is None or not (ours.this == exp.DType.DATE or _is_naive_timestamp(ours)):
                return None
            bounds[operator] = mine
        else:
            return None
        if mine not in keys:
            keys.append(mine)
        conditions.append((conjunct.copy(), side, keys.index(mine)))
    if not equalities or len(bounds) != 2 or bounds[exp.GTE] != bounds[exp.LT]:
        return None
    return keys, conditions


def _lookup_columns(
    select: exp.Select,
    join: exp.Join,
    dimension: str,
    aliases: t.Collection[str],
    dimension_types: t.Mapping[str, str],
) -> list[exp.Column] | None:
    """The dimension columns ``select`` reads outside ``join``, or ``None`` when that is unknowable."""
    columns: dict[str, exp.Column] = {}
    stack: list[exp.Expr] = [
        child
        for key, value in select.args.items()
        if key != "with_"
        for child in (value if isinstance(value, list) else [value])
        if isinstance(child, exp.Expr) and child is not join
    ]
    while stack:
        node = stack.pop()
        if isinstance(node, (exp.Query, exp.Lateral)) and not isinstance(node.parent, exp.From):
            return None
        if isinstance(node, exp.Star) and not isinstance(node.parent, (exp.Count, exp.Column)):
            return None
        if isinstance(node, exp.Column):
            if node.db or node.table.lower() not in aliases:
                return None
            if node.table.lower() == dimension:
                if (
                    not isinstance(node.this, exp.Identifier)
                    or _declared_type(dimension_types, node.name.lower()) is None
                ):
                    return None
                previous = columns.setdefault(node.name.lower(), node)
                if previous.this != node.this and (previous.this.quoted or node.this.quoted):
                    return None
        stack.extend(node.iter_expressions())
    return [columns[name] for name in sorted(columns)]


def _unused_name(stem: str, used: set[str]) -> str:
    name, count = stem, 1
    while name in used:
        count += 1
        name = f"{stem}_{count}"
    used.add(name)
    return name


def prejoin_distinct_range_lookups(
    expression: E,
    lookups: t.Mapping[str, str],
    columns: t.Mapping[str, t.Mapping[str, str]],
    copy: bool = True,
) -> E:
    """Resolve a date-range dimension join once per distinct probe key instead of once per row.

    For a join of a dimension in ``lookups`` to its named ``WITH`` entry ``p``::

        FROM p JOIN dim AS d ON d.k = p.k AND CAST(p.ts AS DATE) >= d.lo AND CAST(p.ts AS DATE) < d.hi

    a new ``WITH`` entry joins the distinct ``(p.k, CAST(p.ts AS DATE))`` pairs of ``p`` to ``dim``
    on the same conditions, and the query joins that entry back under the alias ``d`` on equality of
    the pair. Each row of ``p`` still gets one row per matching version, overlapping and duplicate
    versions included, and a NULL or unmatched key drops the row as before. It helps when many rows
    share a pair; with mostly unique pairs it only adds work, so the caller names each join.

    A join is rewritten only when all of these hold; otherwise it is left as it is:

    * The statement is a ``SELECT`` or ``INSERT ... SELECT`` whose ``WITH`` is on that query. It has
      no quoted identifier, no ``USING``, ``NATURAL`` or ``ASOF`` join and no ``COLUMNS(...)``.
    * The ``FROM`` source is the ``WITH`` entry that ``lookups`` names for the dimension, and the
      dimension is a table of ``columns``, not a ``WITH`` entry.
    * The join is inner. Its conditions are equalities of a ``p`` column with a dimension column,
      both text or both integer, and exactly one ``>=`` and one ``<`` of ``CAST(p.ts AS DATE)``
      against ``DATE`` dimension columns, where ``p.ts`` is a ``DATE`` or a timestamp without time
      zone. So the added evaluation over every probe row cannot raise a conversion error.
    * ``p`` is read twice. It and the entries it reads use only tables of ``columns``, with no
      set operation, derived table, column alias list, modified ``*``, window, ``LIMIT``, sample or
      function beyond ``MIN``, ``MAX``, ``COUNT``, ``CASE``, ``CAST``,
      ``COALESCE``, the logical operators and the plain string functions. Every column in them
      resolves to a listed column of a table or an earlier entry. The key types are followed
      through columns passed on by name, alias, ``MIN``, ``MAX`` or ``*`` over a table.
    * Every column of the query is qualified, and it has no ``*`` and no subquery outside ``FROM``.

    ``columns`` is taken as true: a listed table must be stored data with those column types, not
    a view over volatile functions. Where no join applies, ``expression`` itself is returned,
    not copied.

    Args:
        expression: the statement to rewrite.
        lookups: dimension table name to the name of the ``WITH`` entry it may be prejoined from.
        columns: table name to its column types, for the dimensions and every table the entries read.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten statement.
    """
    query = expression.expression if isinstance(expression, exp.Insert) else expression
    if not isinstance(query, exp.Select):
        return expression
    with_ = query.args.get("with_")
    from_ = query.args.get("from_")
    source = from_.this if from_ else None
    if with_ is None or not _is_plain_table(source) or source.db:
        return expression
    probe_source = source.name.lower()
    wanted = {name.lower() for name, probe in lookups.items() if probe.lower() == probe_source}
    joins = query.args.get("joins") or []
    candidates = [
        index
        for index, join in enumerate(joins)
        if isinstance(join.this, exp.Table) and join.this.name.lower() in wanted
    ]
    if not candidates:
        return expression

    ctes = {cte.alias.lower(): cte for cte in with_.expressions}
    aliases = [node.alias_or_name.lower() for node in (source, *(join.this for join in joins))]
    if (
        with_.args.get("recursive")
        or (query is not expression and expression.args.get("with_"))
        or query.args.get("laterals")
        or len(ctes) != len(with_.expressions)
        or probe_source not in ctes
        or len(set(aliases)) != len(aliases)
        or "" in aliases
    ):
        return expression
    used: set[str] = set()
    for node in expression.walk():
        if isinstance(node, exp.Identifier):
            if node.quoted:
                return expression
            used.add(node.name.lower())
        elif isinstance(node, exp.Columns) or (
            isinstance(node, exp.Join) and (node.args.get("using") or node.args.get("method"))
        ):
            return expression
    tables = {name.lower(): spec for name, spec in columns.items()}
    if not _is_repeatable_source(probe_source, ctes, tables):
        return expression

    plans = []
    probe = aliases[0]
    for index in candidates:
        join, dimension = joins[index], aliases[index + 1]
        table = join.this
        name = table.name.lower()
        if not _is_plain_table(table) or table.db or name in ctes or name not in tables:
            continue
        match = _range_lookup_keys(
            join,
            probe,
            dimension,
            lambda column: _traced_type(probe_source, column, ctes, tables),
            tables[name],
        )
        if match is None:
            continue
        read = _lookup_columns(query, join, dimension, aliases, tables[name])
        if read is not None:
            plans.append((index, *match, read))
    if not plans:
        return expression

    if copy:
        expression = expression.copy()
        query = t.cast(
            exp.Select,
            expression.expression if isinstance(expression, exp.Insert) else expression,
        )
        source = query.args["from_"].this
    probe_alias = source.args["alias"].this if source.args.get("alias") else source.this
    for position, keys, conditions, read in plans:
        join = query.args["joins"][position]
        table = join.this
        names = [_unused_name(f"__bb_k{index}", used) for index in range(len(keys))]
        lookup = _unused_name("__bb_lookup", used)
        distinct = exp.Select(
            distinct=exp.Distinct(),
            expressions=[exp.alias_(key.copy(), name) for key, name in zip(keys, names)],
            from_=exp.From(this=source.copy()),
        )
        for condition, side, index in conditions:
            condition.set(side, exp.column(names[index], probe_alias.copy()))
        body = exp.Select(
            expressions=[
                *(exp.column(name, probe_alias.copy()) for name in names),
                *(column.copy() for column in read),
            ],
            from_=exp.From(
                this=exp.Subquery(this=distinct, alias=exp.TableAlias(this=probe_alias.copy()))
            ),
            joins=[
                exp.Join(
                    this=table.copy(),
                    on=exp.and_(*(condition for condition, _, _ in conditions), copy=False),
                )
            ],
        )
        query.with_(lookup, as_=body, copy=False)
        qualifier = table.args["alias"].this if table.args.get("alias") else table.this
        join.set("this", exp.table_(lookup, alias=qualifier.copy()))
        join.set(
            "on",
            exp.and_(
                *(
                    exp.EQ(this=exp.column(name, qualifier.copy()), expression=key.copy())
                    for key, name in zip(keys, names)
                ),
                copy=False,
            ),
        )
    return expression
