"""Subquery rewrites maintained by the BenchBox fork.

Each rewrite takes and returns an expression (``copy=True`` by default) and leaves every gate
(which columns are known not to be NULL, which schema) to the caller.
"""

from __future__ import annotations

import typing as t
from itertools import islice

from sqlglot import exp
from sqlglot.dialects.dialect import DialectType
from sqlglot.helper import name_sequence
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, ScopeType, traverse_scope
from sqlglot.optimizer.unnest_subqueries import decorrelate, unnest

E = t.TypeVar("E", bound=exp.Expr)

_POSITIVE_CONTEXT = (exp.And, exp.Or, exp.Paren, exp.Where, exp.Having, exp.Join)
_NOT_PLAIN_SELECT = (
    "group",
    "having",
    "limit",
    "offset",
    "qualify",
    "windows",
    "with_",
    "laterals",
)


def _single_projection(select: exp.Select) -> exp.Expr | None:
    if len(select.expressions) != 1:
        return None
    projection = select.expressions[0]
    return projection.this if isinstance(projection, exp.Alias) else projection


def _plain_select(query: exp.Expr | None) -> exp.Select | None:
    select = query.unnest() if query is not None else None
    if (
        not isinstance(select, exp.Select)
        or not select.args.get("from_")
        or any(select.args.get(key) for key in _NOT_PLAIN_SELECT)
    ):
        return None
    return select


def _correlated_by_equality(scope: Scope) -> bool:
    return all(isinstance(column.parent, exp.EQ) for column in scope.external_columns)


def not_in_subquery_to_not_exists(
    expression: E,
    non_null_columns: t.Iterable[str],
    copy: bool = True,
) -> E:
    """Rewrite ``x NOT IN (SELECT y FROM ... WHERE p)`` into ``NOT EXISTS (SELECT 1 FROM ... WHERE p AND y = x)``.

    ``NOT IN`` is three-valued (a NULL in the subquery makes it NULL) while ``NOT EXISTS`` is not, and
    engines that plan the first poorly or incorrectly can take the second. The two agree only when
    neither side can be NULL, so a predicate is rewritten only when both the outer expression and the
    subquery's projection are plain columns named in ``non_null_columns``; every other ``NOT IN`` is
    left alone. Only a subquery that is a plain ``SELECT ... FROM ... [WHERE ...]`` (no ``GROUP BY``,
    ``HAVING``, ``LIMIT``, window or ``WITH``) qualifies, and one whose outer and inner column have the
    same unqualified name is skipped, because the correlation would resolve to the inner table.

    The caller asserts that column names are unambiguous: an unqualified outer column is correlated
    by name, so it must not also be a column of a table inside the subquery.

    Args:
        expression: the expression to rewrite.
        non_null_columns: names (case-insensitive, qualifier ignored) of columns that are never NULL.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    names = {name.lower() for name in non_null_columns}
    if copy:
        expression = expression.copy()
    for negation in list(expression.find_all(exp.Not)):
        predicate = negation.this
        if not isinstance(predicate, exp.In):
            continue
        outer = predicate.this
        select = _plain_select(predicate.args.get("query"))
        inner = _single_projection(select) if select is not None else None
        if (
            select is None
            or not isinstance(outer, exp.Column)
            or not isinstance(inner, exp.Column)
            or outer.name.lower() not in names
            or inner.name.lower() not in names
            or (not outer.table and not inner.table and outer.name.lower() == inner.name.lower())
        ):
            continue
        correlated = select.copy()
        correlated.set("expressions", [exp.Literal.number(1)])
        correlated.where(exp.EQ(this=inner.copy(), expression=outer.copy()), copy=False)
        replacement = exp.Not(this=exp.Exists(this=correlated))
        if negation is expression:
            return replacement  # type: ignore[return-value]
        negation.replace(replacement)
    return expression


def in_aggregate_subquery_to_exists(
    expression: E, alias: str = "_in_subquery", copy: bool = True
) -> E:
    """Rewrite ``x IN (SELECT k ... GROUP BY ... HAVING ...)`` into an ``EXISTS`` over that subquery.

    The aggregate subquery becomes a derived table named ``alias`` and the membership test a correlated
    equality: ``EXISTS (SELECT 1 FROM (SELECT k ...) AS alias WHERE alias.k = x)``. Used where an engine
    decorrelates an ``IN`` over a grouped, filtered subquery incorrectly. The two predicates agree
    wherever a NULL result and a false one filter the same rows, so only an ``IN`` reached through
    ``AND``, ``OR`` and parentheses from a ``WHERE``, ``HAVING`` or ``ON`` is rewritten, never one under
    ``NOT`` or inside a function or ``CASE``. The subquery needs one projection with an output name and a
    ``GROUP BY`` or ``HAVING``; every other ``IN`` is left alone.

    Args:
        expression: the expression to rewrite.
        alias: the name of the derived table that wraps the subquery.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for predicate in list(expression.find_all(exp.In)):
        subquery = predicate.args.get("query")
        select = subquery.unnest() if subquery is not None else None
        if (
            not isinstance(select, exp.Select)
            or len(select.expressions) != 1
            or not (select.args.get("group") or select.args.get("having"))
            or not select.expressions[0].alias_or_name
        ):
            continue
        parent = predicate.parent
        while isinstance(parent, (exp.And, exp.Or, exp.Paren)):
            parent = parent.parent
        if not isinstance(parent, (exp.Where, exp.Having, exp.Join)):
            continue
        key = select.expressions[0].alias_or_name
        correlated = exp.select(exp.Literal.number(1)).from_(
            exp.Subquery(this=select.copy(), alias=exp.TableAlias(this=exp.to_identifier(alias)))
        )
        correlated.where(
            exp.EQ(this=exp.column(key, table=alias), expression=predicate.this.copy()), copy=False
        )
        replacement = exp.Exists(this=correlated)
        if predicate is expression:
            return replacement  # type: ignore[return-value]
        predicate.replace(replacement)
    return expression


def decorrelate_subqueries(
    expression: E,
    schema: t.Mapping[str, t.Mapping[str, str]],
    dialect: DialectType = None,
    copy: bool = True,
    scalar_operands: bool = False,
) -> E:
    """Turn scalar, correlated and ``IN`` subqueries into joins against derived tables.

    A scalar subquery becomes a cross join (an uncorrelated one) or a left join on its correlation keys
    to a derived table grouped by them, and a correlated or aggregated ``IN`` or ``EXISTS`` becomes a
    join with a null check, which is what an engine without decorrelation needs. This is SQLGlot's own
    ``unnest_subqueries`` after two preparations: columns are qualified from ``schema`` (the
    optimizer cannot tell what a subquery correlates with otherwise) and comma joins in selects that
    contain subqueries become ``CROSS JOIN``, because a left join added after ``FROM a, b`` binds
    to ``b`` only. Projections keep their output names as explicit aliases and table references get
    aliases; identifiers are not quoted or case-normalized.

    ``NOT IN`` is left as it is (it is three-valued; see ``not_in_subquery_to_not_exists``), and so is a
    correlated subquery that correlates through anything but equality (``l.k <> o.k``), which SQLGlot
    decorrelates with array functions that not every engine has and some evaluate differently on an
    empty array.

    Args:
        expression: the expression to rewrite.
        schema: table name to ``{column: type}``, covering every table the expression reads.
        dialect: the dialect the expression is written in, used for name resolution.
        copy: rewrite a copy instead of mutating ``expression``.
        scalar_operands: also turn an uncorrelated scalar subquery that is an operand in ``WHERE`` or
            ``HAVING`` and that ``unnest_subqueries`` keeps (see ``_scalar_operands_to_joins``).

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    expression = qualify(
        expression,
        dialect=dialect,
        schema=dict(schema),
        expand_stars=False,
        validate_qualify_columns=False,
        quote_identifiers=False,
        identify=False,
    )
    for select in expression.find_all(exp.Select):
        if sum(1 for _ in select.find_all(exp.Select)) > 1:
            for join in select.args.get("joins") or []:
                if not any(
                    join.args.get(key) for key in ("kind", "side", "on", "using", "method")
                ) and isinstance(join.this, (exp.Table, exp.Subquery)):
                    join.set("kind", "CROSS")
    next_alias_name = name_sequence("_u_")
    for scope in traverse_scope(expression):
        inner = scope.expression
        parent = inner.parent_select
        if not parent:
            continue
        if scope.external_columns:
            if scope.scope_type != ScopeType.SET_OPERATION and _correlated_by_equality(scope):
                decorrelate(inner, parent, scope.external_columns, next_alias_name)
        elif scope.scope_type == ScopeType.SUBQUERY:
            unnest(inner, parent, next_alias_name)
    if scalar_operands:
        _scalar_operands_to_joins(expression, next_alias_name)
    return expression


_NOT_OPERAND_CONTEXT = (
    exp.Exists,
    exp.In,
    exp.Any,
    exp.All,
    exp.Lambda,
    exp.Window,
    exp.Unnest,
    exp.Subquery,
)


def _scalar_operand_placement(subquery: exp.Subquery) -> tuple[exp.Select, bool] | None:
    """The ``SELECT`` whose ``WHERE`` or ``HAVING`` holds ``subquery`` as an operand, and whether an aggregate encloses it."""
    in_aggregate = False
    child: exp.Expr = subquery
    node = subquery.parent
    while node is not None and not isinstance(node, exp.Select):
        if isinstance(node, _NOT_OPERAND_CONTEXT):
            return None
        in_aggregate = in_aggregate or isinstance(node, exp.AggFunc)
        child = node
        node = node.parent
    if node is None or child.arg_key not in ("where", "having") or not node.args.get("from_"):
        return None
    if any(
        isinstance(projection, exp.Star)
        or (isinstance(projection, exp.Column) and projection.is_star)
        for projection in node.selects
    ):
        return None
    if in_aggregate and child.arg_key == "having":
        return None
    return node, child.arg_key == "having"


def _scalar_output_name(scope: Scope, query: exp.Select) -> str | None:
    if len(query.selects) != 1:
        return None
    projection = query.selects[0]
    if isinstance(projection, exp.Star):
        from_ = query.args.get("from_")
        source = (
            scope.sources.get(from_.this.alias_or_name)
            if from_ and not query.args.get("joins")
            else None
        )
        outputs = source.expression if isinstance(source, Scope) else None
        names = outputs.named_selects if isinstance(outputs, exp.Query) else []
        name = names[0] if len(names) == 1 else ""
    else:
        name = projection.alias_or_name
    return name if name and name != "*" else None


def _pinned_columns(where: exp.Where | None) -> set[str]:
    pinned: set[str] = set()
    for conjunct in _split_and(where.this) if where else []:
        if isinstance(conjunct, exp.EQ):
            for column, value in (
                (conjunct.this, conjunct.expression),
                (conjunct.expression, conjunct.this),
            ):
                if isinstance(column, exp.Column) and isinstance(value, exp.Literal):
                    pinned.add(column.sql())
    return pinned


def _returns_at_most_one_row(scope: Scope, query: exp.Expr) -> bool:
    """Whether ``query`` returns no more than one row, from its shape alone.

    That is the case for ``LIMIT 1``, for aggregates without ``GROUP BY``, for a ``GROUP BY`` whose
    columns are each fixed by an equality with a literal in ``WHERE``, and for ``SELECT *`` of a single
    source that is itself such a query.
    """
    if not isinstance(query, exp.Select):
        return False
    limit = query.args.get("limit")
    if (
        limit is not None
        and isinstance(limit.expression, exp.Literal)
        and limit.expression.name == "1"
    ):
        return True
    group = query.args.get("group")
    if group is None:
        aggregates = [
            node
            for projection in query.selects
            for node in projection.find_all(exp.AggFunc)
            if node.find_ancestor(exp.Window, exp.Select) is query
        ]
        if aggregates:
            return True
        projection = query.selects[0] if len(query.selects) == 1 else None
        from_ = query.args.get("from_")
        if isinstance(projection, exp.Star) and from_ and not query.args.get("joins"):
            source = scope.sources.get(from_.this.alias_or_name)
            return isinstance(source, Scope) and _returns_at_most_one_row(source, source.expression)
        return False
    if any(group.args.get(key) for key in ("grouping_sets", "rollup", "cube", "totals", "all")):
        return False
    pinned = _pinned_columns(query.args.get("where"))
    return all(isinstance(key, exp.Column) and key.sql() in pinned for key in group.expressions)


def _has_unqualified_column(query: exp.Select) -> bool:
    outputs = set(query.named_selects)
    return any(
        not column.table
        and not (
            column.name in outputs
            and column.find_ancestor(exp.Order, exp.Select) is query.args.get("order")
        )
        for column in query.find_all(exp.Column)
    )


def _hoist_scalar_operand(
    scope: Scope, subquery: exp.Subquery, next_alias_name: t.Callable[[], str]
) -> bool:
    query = scope.expression
    if (
        not isinstance(query, exp.Select)
        or subquery.args.get("alias")
        or not _is_scalar_position(subquery)
        or _external_columns(subquery)
        or _has_unqualified_column(query)
        or not _returns_at_most_one_row(scope, query)
    ):
        return False
    name = _scalar_output_name(scope, query)
    placement = _scalar_operand_placement(subquery)
    if name is None or placement is None:
        return False
    outer, in_having = placement
    alias = next_alias_name()
    one_row = exp.select(exp.alias_(exp.Max(this=exp.column(name, table="_q")), name)).from_(
        exp.Subquery(this=query, alias=exp.TableAlias(this=exp.to_identifier("_q"))), copy=False
    )
    reference: exp.Expr = exp.column(name, table=alias)
    subquery.replace(exp.Max(this=reference) if in_having else reference)
    outer.append(
        "joins",
        exp.Join(
            this=exp.Subquery(this=one_row, alias=exp.TableAlias(this=exp.to_identifier(alias))),
            kind="CROSS",
        ),
    )
    return True


def _scalar_operands_to_joins(expression: exp.Expr, next_alias_name: t.Callable[[], str]) -> None:
    """Replace an uncorrelated scalar subquery in ``WHERE`` or ``HAVING`` by a column of a one-row derived table.

    ``unnest_subqueries`` keeps a scalar subquery unless it is an aggregate without ``GROUP BY``,
    because its cross join would drop every outer row when the subquery returns no row. Here the
    subquery is wrapped as ``(SELECT MAX(v) AS v FROM (<subquery>) AS _q)``, which returns exactly one
    row, NULL when the subquery returns none, as the scalar subquery evaluates, so the cross join
    keeps the outer rows and the comparison sees the same value. In ``HAVING`` the column is read
    as ``MAX(alias.v)``, which is the value itself because the table has one row. A subquery that returns
    several rows is an error as a scalar, so only a subquery that returns at most one row by its shape
    (see ``_returns_at_most_one_row``) is rewritten, and the ``MAX`` never picks among rows. The subquery
    must read no column of an enclosing query and have qualified columns (the caller's schema qualifies them),
    one named output (a ``SELECT *`` of a one-column CTE or derived table counts) and sit as an operand
    of its own ``SELECT``'s ``WHERE`` or ``HAVING``, outside an aggregate argument of ``HAVING``.
    """
    declined: set[int] = set()
    progress = True
    while progress:
        progress = False
        for scope in traverse_scope(expression):
            subquery = scope.expression.parent
            if (
                scope.scope_type != ScopeType.SUBQUERY
                or not isinstance(subquery, exp.Subquery)
                or id(subquery) in declined
            ):
                continue
            if _hoist_scalar_operand(scope, subquery, next_alias_name):
                progress = True
                break
            declined.add(id(subquery))


_NOT_SCALAR_PARENTS = (
    exp.From,
    exp.Join,
    exp.Exists,
    exp.Any,
    exp.All,
    exp.CTE,
    exp.Lateral,
    exp.Table,
    exp.SetOperation,
    exp.Create,
    exp.Insert,
    exp.Unnest,
    exp.Subquery,
    exp.With,
)
_NOT_AGGREGATABLE = (*_NOT_PLAIN_SELECT, "distinct", "kind", "into", "locks", "operation_modifiers")


def _is_scalar_position(node: exp.Subquery) -> bool:
    parent = node.parent
    if parent is None or isinstance(parent, _NOT_SCALAR_PARENTS):
        return False
    return not (isinstance(parent, exp.In) and node.arg_key == "query")


def _at_most_one_row(value: exp.Expr) -> exp.Expr:
    """``MAX(value)`` that raises when the group has more than one row (see the callers)."""

    def count() -> exp.Count:
        return exp.Count(this=exp.Star())

    message = exp.Case(
        ifs=[
            exp.If(
                this=exp.GT(this=count(), expression=exp.Literal.number(1)),
                true=exp.Concat(
                    expressions=[
                        exp.Literal.string("scalar subquery returned "),
                        exp.cast(count(), exp.DType.TEXT),
                        exp.Literal.string(" rows"),
                    ]
                ),
            )
        ],
        default=exp.Literal.string("0"),
    )
    target = exp.DataType.build("INT")
    target.set("nullable", False)
    checked = exp.Cast(this=message, to=target)
    return exp.Case(
        ifs=[
            exp.If(
                this=exp.EQ(this=checked, expression=exp.Literal.number(0)),
                true=exp.Max(this=value.copy()),
            )
        ]
    )


def aggregate_correlated_scalar_subqueries(expression: E, copy: bool = True) -> E:
    """Make every correlated scalar subquery that is not an aggregate an aggregate that fails on several rows.

    ``(SELECT Value FROM Audit WHERE DataSet = 'x' AND BatchID = a.BatchID)`` becomes
    ``(SELECT CASE WHEN CAST(CASE WHEN COUNT(*) > 1 THEN CONCAT('scalar subquery returned ',
    CAST(COUNT(*) AS TEXT), ' rows') ELSE '0' END AS INT) = 0 THEN MAX(Value) END FROM Audit WHERE
    DataSet = 'x' AND BatchID = a.BatchID)``, which engines that refuse a correlated scalar
    subquery unless it is aggregated (DataFusion) can plan. Over no rows the result is NULL, as the
    bare subquery is, and over one row it is that row's value, of the same type. Over several rows the
    original is an error, and so is this: the string cast of ``'scalar subquery returned 2 rows'`` to
    an integer raises when the group has more than one row and succeeds on ``'0'`` otherwise, so the
    error never depends on how an engine orders or short-circuits a ``CASE`` or ``AND``, and the
    count keeps it from being folded at plan time. The cast target is not nullable, because ClickHouse
    turns a failed cast to ``Nullable`` into NULL. The result never silently picks one of several rows.

    A subquery qualifies when it sits where a value is expected (not in ``FROM``, ``IN``,
    ``EXISTS`` or a set operation), is a plain ``SELECT <one expression> FROM ... [WHERE ...]`` with
    no aggregate, window function, ``DISTINCT``, ``GROUP BY``, ``HAVING``, ``LIMIT`` or nested
    subquery, and a column of its ``WHERE``, ``JOIN`` or projection is qualified by a source
    that its own ``FROM`` does not define (the outer query). An unqualified column is never
    taken for an outer reference, so a correlation written without a qualifier is not rewritten.
    Every other subquery is left alone, aggregate and uncorrelated ones included.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for subquery in list(expression.find_all(exp.Subquery)):
        select = subquery.this
        if (
            not _is_scalar_position(subquery)
            or subquery.args.get("alias")
            or not isinstance(select, exp.Select)
            or not select.args.get("from_")
            or len(select.expressions) != 1
            or any(select.args.get(key) for key in _NOT_AGGREGATABLE)
        ):
            continue
        projection = select.expressions[0]
        value = projection.this if isinstance(projection, exp.Alias) else projection
        if isinstance(value, exp.Star) or value.find(exp.AggFunc, exp.Window, exp.Query):
            continue
        if any(node is not select for node in select.find_all(exp.Query)):
            continue
        sources = {select.args["from_"].this.alias_or_name.lower()}
        sources.update(join.this.alias_or_name.lower() for join in select.args.get("joins") or [])
        if not any(
            column.table and column.table.lower() not in sources
            for column in select.find_all(exp.Column)
        ):
            continue
        value.replace(_at_most_one_row(value))
    return expression


def _ancestors_until(node: exp.Expr, stop: exp.Expr) -> t.Iterator[exp.Expr]:
    current = node.parent
    while current is not None and current is not stop:
        yield current
        current = current.parent


def _select_sources(select: exp.Select) -> dict[str, exp.Expr]:
    sources: dict[str, exp.Expr] = {}
    from_ = select.args.get("from_")
    if from_ is not None:
        sources[from_.this.alias_or_name.lower()] = from_.this
    for join in select.args.get("joins") or []:
        sources[join.this.alias_or_name.lower()] = join.this
    return sources


def _holds_subquery(conjunct: exp.Expr, subquery: exp.Subquery) -> bool:
    return any(query is subquery for query in conjunct.find_all(exp.Query))


def _correlated_scalar_filter(conjunct: exp.Expr, reachable: set[str], single_source: bool) -> bool:
    """Whether ``conjunct`` holds only correlated scalar subqueries that read ``reachable`` sources.

    Such a conjunct can be copied into the key query, where the copy is decorrelated like any other.
    """
    stack = [conjunct]
    while stack:
        node = stack.pop()
        if isinstance(node, exp.Query):
            external = _external_columns(node)
            if (
                not isinstance(node, exp.Subquery)
                or isinstance(node.parent, (exp.In, exp.Exists, exp.Any, exp.All))
                or not external
                or not all(column.table.lower() in reachable for column in external)
            ):
                return False
            continue
        if isinstance(node, exp.Column) and not (
            node.table.lower() in reachable if node.table else single_source
        ):
            return False
        stack.extend(node.iter_expressions())
    return True


def _only_filters_on(conjunct: exp.Expr, subquery: exp.Subquery) -> bool:
    """Whether ``conjunct`` is a filter on the value of ``subquery`` (and of scalar sibling subqueries).

    The original need not compute ``subquery`` for rows the rest of such a single expression rejects,
    so the key query does not apply it. An ``IN``, ``EXISTS`` or ``ANY``/``ALL`` subquery in it makes
    the conjunct a row filter the key query cannot apply.
    """
    if not _holds_subquery(conjunct, subquery):
        return False
    stack = [conjunct]
    while stack:
        node = stack.pop()
        if isinstance(node, exp.Query):
            if not isinstance(node, exp.Subquery) or isinstance(
                node.parent, (exp.In, exp.Exists, exp.Any, exp.All)
            ):
                return False
            continue
        stack.extend(node.iter_expressions())
    return True


def _external_columns(query: exp.Expr) -> list[exp.Column]:
    """Qualified columns of ``query`` that no ``SELECT`` between the column and ``query`` defines."""
    external = []
    sources: dict[int, dict[str, exp.Expr]] = {}
    for column in query.find_all(exp.Column):
        if not column.table:
            continue
        qualifier = column.table.lower()
        node: exp.Expr | None = column
        defined = False
        while node is not None:
            if isinstance(node, exp.Select):
                if id(node) not in sources:
                    sources[id(node)] = _select_sources(node)
                if qualifier in sources[id(node)]:
                    defined = True
                    break
            if node is query:
                break
            node = node.parent
        if not defined:
            external.append(column)
    return external


def _holds_correlated_query(select: exp.Select) -> bool:
    """Whether a query nested in ``select`` reads a qualified column it does not define."""
    sources: dict[int, dict[str, exp.Expr]] = {}
    for column in select.find_all(exp.Column):
        if not column.table:
            continue
        query = t.cast(exp.Query, column.find_ancestor(exp.Query))
        if query is select:
            continue
        if id(query) not in sources:
            sources[id(query)] = _select_sources(query) if isinstance(query, exp.Select) else {}
        if column.table.lower() not in sources[id(query)]:
            return True
    return False


def _candidate_shape(subquery: exp.Subquery) -> bool:
    """Whether ``subquery`` is a plain aggregate scalar subquery the decorrelation may rewrite."""
    select = subquery.this
    if (
        not _is_scalar_position(subquery)
        or subquery.args.get("alias")
        or not isinstance(select, exp.Select)
        or not select.args.get("from_")
        or len(select.expressions) != 1
        or any(select.args.get(key) for key in _NOT_AGGREGATABLE)
    ):
        return False
    projection = select.expressions[0]
    value = projection.this if isinstance(projection, exp.Alias) else projection
    return not (
        isinstance(value, exp.Star)
        or not value.find(exp.AggFunc)
        or value.find(exp.Window, exp.Query)
    )


# A statement has outgrown the decorrelation that copies filters on other subqueries once it holds
# more than ``_MAX_SUBQUERIES`` subqueries or took more than ``_MAX_ATTEMPTS`` attempts. Both limits rise
# to ``_MAX_GROWTH`` per subquery it started with.
_MAX_SUBQUERIES = 8_000
_MAX_ATTEMPTS = 2_000
_MAX_GROWTH = 50


_NULL_SKIPPING_AGGREGATES = (
    exp.Max,
    exp.Min,
    exp.Sum,
    exp.Avg,
    exp.Count,
    exp.Stddev,
    exp.StddevPop,
    exp.StddevSamp,
    exp.Variance,
    exp.VariancePop,
    exp.ArgMax,
    exp.ArgMin,
    exp.ApproxDistinct,
)


# Nodes that cannot raise on any input: columns, literals, comparisons, boolean logic, CASE,
# COALESCE, and the NULL-skipping aggregates the rewrite gates. Everything else (casts, arithmetic,
# string and date functions, any other function) may raise, so a key query that evaluates it for
# rows the outer query filters out could fail where the original does not.
_NON_RAISING = (
    exp.Column,
    exp.Identifier,
    exp.Literal,
    exp.Null,
    exp.Boolean,
    exp.Paren,
    exp.Star,
    exp.Tuple,
    exp.Distinct,
    exp.EQ,
    exp.NEQ,
    exp.LT,
    exp.LTE,
    exp.GT,
    exp.GTE,
    exp.NullSafeEQ,
    exp.NullSafeNEQ,
    exp.And,
    exp.Or,
    exp.Not,
    exp.Is,
    exp.In,
    exp.Between,
    exp.Like,
    exp.ILike,
    exp.Case,
    exp.If,
    exp.Coalesce,
    *_NULL_SKIPPING_AGGREGATES,
)


def _may_raise(node: exp.Expr) -> bool:
    """Whether ``node`` holds anything outside ``_NON_RAISING``."""
    return any(not isinstance(child, _NON_RAISING) for child in node.walk())


def _gate_aggregate(aggregate: exp.AggFunc, marker: exp.Expr) -> bool:
    """Make an aggregate ignore the single all-NULL row a key without matching rows is joined to.

    Every argument becomes ``CASE WHEN marker IS NULL THEN NULL ELSE arg END``, so ``SUM``, ``MAX``,
    ``COUNT(1)`` and the like see no row for such a key (NULL, or 0 for ``COUNT``) as they do over no
    rows. That holds only for aggregates that skip NULL inputs; one that keeps them (``ARRAY_AGG``,
    ``JSON_ARRAYAGG``) would return ``[NULL]`` instead of NULL, so only the aggregates of
    ``_NULL_SKIPPING_AGGREGATES`` are gated and any other makes this return ``False``. ``FILTER`` is
    not used because not every engine accepts it. Also ``False`` for an aggregate whose arguments
    cannot be wrapped (``ORDER BY`` or ``IGNORE NULLS`` inside, extra non-literal arguments).
    """
    if not isinstance(aggregate, _NULL_SKIPPING_AGGREGATES):
        return False

    def gated(argument: exp.Expr) -> exp.Expr:
        return exp.Case(
            ifs=[exp.If(this=exp.Is(this=marker.copy(), expression=exp.null()), true=exp.null())],
            default=argument,
        )

    for key, argument in list(aggregate.args.items()):
        if not isinstance(argument, exp.Expr):
            continue
        if key in ("this", "expression"):
            if isinstance(argument, exp.Distinct):
                argument.set("expressions", [gated(e) for e in argument.expressions])
            elif isinstance(
                argument, (exp.Order, exp.IgnoreNulls, exp.RespectNulls, exp.HavingMax)
            ):
                return False
            else:
                aggregate.set(key, gated(argument))
        elif not isinstance(argument, exp.Literal):
            return False
    return True


def _semijoin_on_enclosing_rows(
    block: exp.Select, conjunct: exp.Expr, reachable: set[str], single_source: bool
) -> exp.Expr | None:
    """``own = enclosing.col`` as ``own IN (SELECT DISTINCT enclosing.col FROM enclosing WHERE ...)``.

    A conjunct of ``block`` that compares its own columns with a column of the query enclosing it
    keeps exactly the rows with a matching enclosing row, so the key query can apply it as a semi-join
    on those rows when the enclosing source is a plain table whose filters are subquery-free (or only
    compare correlated scalar values, a superset). ``None`` when the conjunct has another shape.
    """
    if not isinstance(conjunct, exp.EQ):
        return None
    for own_side, outer_side in (
        (conjunct.this, conjunct.expression),
        (conjunct.expression, conjunct.this),
    ):
        if not isinstance(outer_side, exp.Column) or not outer_side.table:
            continue
        alias = outer_side.table.lower()
        columns = list(own_side.find_all(exp.Column))
        if alias in _select_sources(block) or not columns:
            continue
        if not all(
            (column.table.lower() in reachable) if column.table else single_source
            for column in columns
        ):
            continue
        enclosing: exp.Expr = block
        while enclosing.parent is not None:
            enclosing = enclosing.parent
            if isinstance(enclosing, exp.Select) and alias in _select_sources(enclosing):
                break
        else:
            return None
        source = enclosing.args["from_"].this
        if not isinstance(source, exp.Table) or source.alias_or_name.lower() != alias:
            return None
        if not all(
            _is_result_alias(join.alias_or_name) for join in enclosing.args.get("joins") or []
        ):
            return None
        filters = []
        where = enclosing.args.get("where")
        for part in _split_and(where.this) if where is not None else []:
            if part.find(exp.Query):
                return None
            elif all(
                column.table.lower() == alias if column.table else True
                for column in part.find_all(exp.Column)
            ):
                filters.append(part.copy())
            else:
                return None
        rows = exp.select(outer_side.copy()).distinct().from_(source.copy())
        if filters:
            rows = rows.where(exp.and_(*filters, copy=False), copy=False)
        return exp.In(this=own_side.copy(), query=exp.Subquery(this=rows))
    return None


def _make_comma_join_cross(join: exp.Join) -> None:
    """``FROM a, b`` as ``FROM a CROSS JOIN b``: a join added after a comma join cannot see ``a``."""
    if not any(join.args.get(key) for key in ("kind", "side", "on", "using", "method")):
        join.set("kind", "CROSS")


def _is_result_alias(name: str) -> bool:
    """Whether ``name`` is the alias of a derived table a decorrelation added."""
    return name.lower().startswith("__d") and name[3:].isdigit()


def _reads_subquery(node: exp.Expr) -> bool:
    """Whether ``node`` holds a query or reads the result of a subquery decorrelated earlier."""
    return any(
        isinstance(child, exp.Query)
        or (isinstance(child, exp.Column) and _is_result_alias(child.table))
        for child in node.walk()
    )


def _null_without_rows(value: exp.Expr) -> bool:
    """Whether ``value`` is certainly NULL over no rows. ``COUNT`` and anything not listed is not."""
    if isinstance(value, (exp.Max, exp.Min, exp.Sum, exp.Avg)):
        return True
    if isinstance(value, (exp.Cast, exp.Paren)):
        return _null_without_rows(value.this)
    if isinstance(value, exp.Case) and value.args.get("default") is None:
        return all(_null_without_rows(branch.args["true"]) for branch in value.args["ifs"])
    return False


def _null_rejected_keys(condition: exp.Expr) -> set[str]:
    """The ``__k`` columns a conjunct compares with a column, so a NULL key meets no row."""
    comparisons = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
    return {
        side.name
        for conjunct in _split_and(condition)
        if isinstance(conjunct, comparisons)
        for sides in [(conjunct.this.unnest(), conjunct.expression.unnest())]
        if all(isinstance(side, exp.Column) for side in sides)
        for side in sides
        if side.table == "__k"
    }


def _outer_block(subquery: exp.Subquery, outer_aliases: set[str]) -> exp.Select | None:
    """The nearest ``SELECT`` around ``subquery`` that defines any of ``outer_aliases``."""
    node: exp.Expr = subquery
    while node.parent is not None:
        node = node.parent
        if isinstance(node, exp.Select) and outer_aliases & set(_select_sources(node)):
            return node
    return None


def _compared_keys(select: exp.Select, external: list[exp.Column]) -> tuple[str, ...]:
    """The sources ``select`` reads and its conjuncts that compare them with ``external`` columns."""
    outer = {id(column) for column in external}
    where = select.args.get("where")
    return (
        *(source.sql() for source in _select_sources(select).values()),
        *sorted(
            conjunct.sql()
            for conjunct in (_split_and(where.this) if where is not None else [])
            if any(id(node) in outer for node in conjunct.walk())
        ),
    )


def _needs_filter_copies(expression: exp.Expr) -> set[int]:
    """The ids of the correlated subqueries that need copies of filters on other ones to be rewritten.

    A filter on another scalar subquery of the same block may reject rows whose keys raise when they
    are compared, say through an implicit cast. Without its copy, that is safe only if the other
    subquery compares the same keys the same way, as the original then compares them too.
    """
    compared: dict[int, tuple[exp.Select, tuple[str, ...]]] = {}
    for subquery in expression.find_all(exp.Subquery):
        if not _is_scalar_position(subquery):
            continue
        external = _external_columns(subquery)
        if not external:
            continue
        block = _outer_block(subquery, {column.table.lower() for column in external})
        if block is None:
            continue
        body = subquery.this
        if isinstance(body, exp.Select):
            compared[id(subquery)] = (block, _compared_keys(body, external))
        else:
            # A set operation is taken to compare keys as no other subquery does.
            compared[id(subquery)] = (block, (str(id(subquery)),))

    # Per block, the conjuncts filtering on each comparison, and the conjunct holding each subquery.
    filters: dict[int, dict[tuple[str, ...], set[int]]] = {}
    own: dict[int, int] = {}
    for block in {id(block): block for block, _ in compared.values()}.values():
        where = block.args.get("where")
        conditions = [where.this if where is not None else None]
        conditions += [join.args.get("on") for join in block.args.get("joins") or []]
        for condition in conditions:
            for conjunct in _split_and(condition) if condition is not None else []:
                for subquery in conjunct.find_all(exp.Subquery):
                    entry = compared.get(id(subquery))
                    if entry is not None and entry[0] is block:
                        own[id(subquery)] = id(conjunct)
                        by_keys = filters.setdefault(id(block), {})
                        by_keys.setdefault(entry[1], set()).add(id(conjunct))

    return {
        subquery
        for subquery, (block, keys) in compared.items()
        if any(
            other != keys and conjuncts - {own.get(subquery)}
            for other, conjuncts in filters.get(id(block), {}).items()
        )
    }


def _only_sibling_filters(join: exp.Join, reachable: set[str]) -> bool:
    """Whether the inner ``join`` rejects rows only by filters on correlated scalar subqueries.

    Once the joined table is known to be nonempty, its conditions can be treated like sibling
    filters in a ``WHERE``. A derived table or a plain conjunct may reject rows by itself.
    """
    on = join.args.get("on")
    return (
        on is not None
        and not _reads_subquery(join.this)
        and all(
            _reads_subquery(conjunct) and _correlated_scalar_filter(conjunct, reachable, False)
            for conjunct in _split_and(on)
        )
    )


def _has_rows(source: exp.Expr) -> exp.Exists:
    return exp.Exists(this=exp.select(exp.Literal.number(1)).from_(source.copy(), copy=False))


def _decorrelate_one(
    subquery: exp.Subquery,
    alias: str,
    room: int | None = None,
    commit: bool = True,
    equal_keys: bool = False,
) -> bool:
    """Decorrelate ``subquery`` in place if its shape allows it; only report that without ``commit``.

    The key query normally applies filters and joins that depend on other subqueries, as copies. With
    ``room`` it copies neither: a filter left out counts as one it cannot apply (the caller has to
    rule out the subqueries ``_needs_filter_copies`` names), and the rewrite is declined when an inner
    join that filters by more than those subqueries would be left out, or the key query would still
    copy a correlated subquery or hold more than ``room`` subqueries.
    """
    nest_keys = room is None
    if not _candidate_shape(subquery):
        return False
    select = subquery.this
    projection = select.expressions[0]
    value = projection.this if isinstance(projection, exp.Alias) else projection
    external = _external_columns(subquery)
    if not external:
        return False
    own = _select_sources(select)
    if _holds_correlated_query(select):
        return False
    for join in select.args.get("joins") or []:
        if _external_columns(join.this) or any(
            column.table and column.table.lower() not in own
            for column in (join.args.get("on") or exp.null()).find_all(exp.Column)
        ):
            return False

    # The query block that defines the outer columns, and where its join to the result goes.
    outer_aliases = {column.table.lower() for column in external}
    block = _outer_block(subquery, outer_aliases)
    if block is None or not outer_aliases <= set(_select_sources(block)):
        return False
    if any(block.args.get(key) for key in ("group", "having", "qualify", "windows")):
        return False
    if any(isinstance(projection, exp.Star) for projection in block.expressions):
        return False
    child: exp.Expr = subquery
    below: exp.Expr = subquery
    while child.parent is not block:
        below = child
        child = child.parent  # type: ignore[assignment]
    joins = list(block.args.get("joins") or [])
    position = len(joins)
    if isinstance(child, exp.Join):
        if below.arg_key != "on" and child is not subquery:
            return False
        position = next(i for i, join in enumerate(joins) if join is child)
    earlier = joins[:position]
    if any(join.args.get("side") in ("RIGHT", "FULL") for join in earlier):
        return False
    visible = {block.args["from_"].this.alias_or_name.lower()} | {
        join.this.alias_or_name.lower() for join in earlier
    }
    if not outer_aliases <= visible:
        return False

    # Distinct values of the outer columns, over the block's sources before the join.
    # Keyed by the column as written (case and quoting included): a case-sensitive engine may hold two
    # columns that differ only in case, and each key is emitted as a copy of the original column.
    keys: dict[str, tuple[str, exp.Column]] = {}
    for column in external:
        keys.setdefault(column.sql(), (f"k{len(keys)}", column.copy()))
    key_source = block.args["from_"].this.copy()
    key_source.set("joins", None)
    key_select = exp.select(
        *[exp.alias_(column.copy(), key) for key, column in keys.values()]
    ).distinct()
    key_select = key_select.from_(key_source)
    # Only keys the outer query can reach are computed, so a value that raises (the single-row check, a
    # cast) is not evaluated for rows the outer query filters out. Joins that filter rows stay in the key
    # query, the join the subquery sits in joins it with the conjuncts that hold no subquery, and the
    # block's WHERE is applied where its columns are available.
    reachable = {block.args["from_"].this.alias_or_name.lower()} | {
        join.this.alias_or_name.lower() for join in earlier
    }
    if isinstance(child, exp.Join) and not child.args.get("side"):
        reachable.add(child.this.alias_or_name.lower())
    unapplied = isinstance(child, exp.Join) and (
        bool(child.args.get("side"))
        or any(not join.args.get("side") for join in joins[position + 1 :])
    )
    on_conjuncts: list[exp.Expr] = []
    if isinstance(child, exp.Join) and child.args.get("on") is not None:
        for conjunct in _split_and(child.args["on"]):
            if not (nest_keys or _holds_subquery(conjunct, subquery)) and _reads_subquery(conjunct):
                unapplied = True
            elif not conjunct.find(exp.Query) or (
                not _holds_subquery(conjunct, subquery)
                and _correlated_scalar_filter(conjunct, reachable, False)
            ):
                on_conjuncts.append(conjunct)
            elif not _only_filters_on(conjunct, subquery):
                unapplied = True
    # An unqualified column belongs to the FROM source when it is the only one (the derived tables this
    # rewrite added for earlier subqueries have their own names and do not count).
    single_source = all(_is_result_alias(join.alias_or_name) for join in joins)
    where = block.args.get("where")
    key_filters = []
    for conjunct in _split_and(where.this) if where is not None else []:
        if not (nest_keys or _holds_subquery(conjunct, subquery)) and _reads_subquery(conjunct):
            unapplied = True
            continue
        if conjunct.find(exp.Query):
            # A filter on this very subquery's value is not one the key query can apply (the original
            # need not compute the value for rows another conjunct rejects). A filter on other
            # correlated scalar subqueries is applied as a copy, which is decorrelated in turn; any
            # other subquery conjunct is a filter lost.
            if _only_filters_on(conjunct, subquery):
                continue
            if _holds_subquery(conjunct, subquery) or not _correlated_scalar_filter(
                conjunct, reachable, single_source
            ):
                unapplied = True
            else:
                key_filters.append(conjunct.copy())
            continue
        if all(
            (column.table.lower() in reachable) if column.table else single_source
            for column in conjunct.find_all(exp.Column)
        ):
            key_filters.append(conjunct.copy())
            continue
        semijoin = _semijoin_on_enclosing_rows(block, conjunct, reachable, single_source)
        if semijoin is None:
            unapplied = True
        else:
            key_filters.append(semijoin)
    needed = set(outer_aliases)
    for conjunct in [*key_filters, *on_conjuncts]:
        needed |= {c.table.lower() for c in conjunct.find_all(exp.Column) if c.table}
    kept = []
    for join in reversed(earlier):
        if join.this.alias_or_name.lower() not in needed:
            if join.args.get("side"):
                continue
            if not nest_keys and _reads_subquery(join):
                # A hoisted result always has a row. A real table may be empty even when
                # its ON clause consists entirely of sibling filters.
                if not (
                    isinstance(join.this, exp.Subquery) and _is_result_alias(join.alias_or_name)
                ):
                    if not _only_sibling_filters(join, reachable):
                        return False
                    # An empty anti join retains every outer row.
                    if join.kind != "ANTI":
                        key_filters.append(_has_rows(join.this))
                unapplied = True
                continue
        kept.append(join)
        needed |= {c.table.lower() for c in join.find_all(exp.Column) if c.table}
    chain = [join.copy() for join in reversed(kept)]
    for join in chain:
        _make_comma_join_cross(join)
    if isinstance(child, exp.Join) and not child.args.get("side"):
        if nest_keys or on_conjuncts or child.this.alias_or_name.lower() in needed:
            chain.append(
                exp.Join(
                    this=child.this.copy(),
                    on=exp.and_(*[c.copy() for c in on_conjuncts], copy=False)
                    if on_conjuncts
                    else None,
                    kind=None if on_conjuncts else "CROSS",
                )
            )
        else:
            if _reads_subquery(child.this):
                return False
            key_filters.append(_has_rows(child.this))
            unapplied = True
    if chain:
        key_select.set("joins", chain)
    if key_filters:
        key_select = key_select.where(exp.and_(*key_filters, copy=False), copy=False)
    if _external_columns(key_select):
        return False
    if room is not None:
        copied = list(key_select.find_all(exp.Subquery))
        if len(copied) > room or any(
            _is_scalar_position(nested) and _external_columns(nested) for nested in copied
        ):
            return False

    # The subquery's own rows, with the columns the correlation and the value read.
    inner: dict[str, tuple[str, exp.Expr]] = {}

    def to_derived(node: exp.Expr) -> exp.Expr:
        def visit(column: exp.Expr) -> exp.Expr:
            if not isinstance(column, exp.Column):
                return column
            if column.table and column.table.lower() not in own:
                return exp.column(keys[column.sql()][0], table="__k")
            name = inner.setdefault(column.sql(), (f"c{len(inner)}", column.copy()))[0]
            return exp.column(name, table="__s")

        return node.transform(visit, copy=False)

    local: list[exp.Expr] = []
    correlated: list[exp.Expr] = []
    where = select.args.get("where")
    for conjunct in _split_and(where.this) if where is not None else []:
        outer_refs = any(
            column.table
            and column.table.lower() not in own
            and not any(isinstance(node, exp.Query) for node in _ancestors_until(column, conjunct))
            for column in conjunct.find_all(exp.Column)
        )
        if outer_refs:
            if conjunct.find(exp.Query):
                return False
            correlated.append(conjunct.copy())
        else:
            local.append(conjunct.copy())
    if not correlated:
        return False
    if unapplied and any(_may_raise(node) for node in (value, *correlated)):
        return False
    condition = exp.and_(*[to_derived(c) for c in correlated], copy=False)
    result = to_derived(value.copy())
    marker = exp.column("__m", table="__s")
    for aggregate in list(result.find_all(exp.AggFunc)):
        if isinstance(aggregate, exp.Count) and isinstance(aggregate.this, exp.Star):
            aggregate.set("this", marker.copy())
            continue
        if not _gate_aggregate(aggregate, marker):
            return False
    if not commit:
        return True
    plain_keys = (
        _null_rejected_keys(condition) if equal_keys and _null_without_rows(value) else set()
    )

    rows_source = select.args["from_"].this.copy()
    rows_source.set("joins", None)
    rows = exp.select(exp.alias_(exp.true(), "__m")).from_(rows_source)
    if select.args.get("joins"):
        rows.set("joins", [join.copy() for join in select.args["joins"]])
    if local:
        rows = rows.where(exp.and_(*local, copy=False), copy=False)
    for name, source_column in inner.values():
        rows.select(exp.alias_(source_column, name), copy=False)

    grouped = exp.select(
        *[exp.column(key, table="__k") for key, _ in keys.values()],
        exp.alias_(result, "v"),
    ).from_(exp.Subquery(this=key_select, alias=exp.TableAlias(this=exp.to_identifier("__k"))))
    grouped.set(
        "joins",
        [
            exp.Join(
                this=exp.Subquery(this=rows, alias=exp.TableAlias(this=exp.to_identifier("__s"))),
                side="LEFT",
                on=condition,
            )
        ],
    )
    grouped.set(
        "group", exp.Group(expressions=[exp.column(key, table="__k") for key, _ in keys.values()])
    )

    attach = exp.Join(
        this=exp.Subquery(this=grouped, alias=exp.TableAlias(this=exp.to_identifier(alias))),
        side="LEFT",
        on=exp.and_(
            *[
                exp.Paren(
                    this=(exp.EQ if key in plain_keys else exp.NullSafeEQ)(
                        this=column.copy(),
                        expression=exp.column(key, table=alias),
                    )
                )
                for key, column in keys.values()
            ],
            copy=False,
        ),
    )
    for join in [*earlier, *joins[position:]]:
        _make_comma_join_cross(join)
    block.set("joins", [*earlier, attach, *joins[position:]])
    subquery.replace(exp.column("v", table=alias))
    return True


def _split_and(node: exp.Expr) -> list[exp.Expr]:
    if isinstance(node, exp.And):
        return _split_and(node.this) + _split_and(node.expression)
    if isinstance(node, exp.Paren) and isinstance(node.this, exp.And):
        return _split_and(node.this)
    return [node]


def _uncorrelated_hoist_parts(subquery: exp.Subquery) -> tuple[exp.Select, exp.Expr] | None:
    select = subquery.this
    if (
        not _is_scalar_position(subquery)
        or subquery.args.get("alias")
        or not isinstance(select, exp.Select)
        or not select.args.get("from_")
        or len(select.expressions) != 1
        or any(select.args.get(key) for key in _NOT_AGGREGATABLE)
        or select.find(exp.Subquery)
    ):
        return None
    body: exp.Expr | None = subquery.parent
    below: exp.Expr = subquery
    while body is not None and not isinstance(body, exp.Select):
        if isinstance(body, exp.Query):
            return None
        below = body
        body = body.parent
    if (
        not isinstance(body, exp.Select)
        or not isinstance(body.parent, exp.Subquery)
        or not _candidate_shape(body.parent)
        or not _is_scalar_position(body.parent)
        or not _external_columns(body.parent)
        or isinstance(below, (exp.Join, exp.From))
        or any(isinstance(ancestor, exp.Join) for ancestor in _ancestors_until(subquery, body))
        or _external_columns(subquery)
    ):
        return None
    projection = select.expressions[0]
    value = projection.this if isinstance(projection, exp.Alias) else projection
    if value.find(exp.Window):
        return None
    return body, value


def _hoist_uncorrelated(
    subquery: exp.Subquery, alias: str, parts: tuple[exp.Select, exp.Expr]
) -> exp.Subquery:
    body, value = parts
    if not value.find(exp.AggFunc):
        value.replace(_at_most_one_row(value))
    one_row = subquery.this.copy()
    one_row.set("expressions", [exp.alias_(one_row.expressions[0].unalias(), "v")])
    derived = exp.Subquery(this=one_row, alias=exp.TableAlias(this=exp.to_identifier(alias)))
    body.append("joins", exp.Join(this=derived, kind="CROSS"))
    subquery.replace(exp.column("v", table=alias))
    return t.cast(exp.Subquery, body.parent)


def decorrelate_aggregate_scalar_subqueries(
    expression: E, copy: bool = True, equal_keys: bool = False
) -> E:
    """Turn correlated aggregate scalar subqueries into ``LEFT JOIN``s of grouped derived tables.

    ``(SELECT MAX(v) FROM t WHERE t.k <= a.k AND t.f = 1)`` in a query block over ``a`` becomes a
    column of ``LEFT JOIN (SELECT k0 AS k0, MAX(s.v) AS v FROM (SELECT DISTINCT a.k AS k0 FROM a)
    AS __k LEFT JOIN (SELECT TRUE AS __m, t.v AS c0, t.k AS c1 FROM t WHERE t.f = 1) AS __s
    ON __s.c1 <= __k.k0 GROUP BY __k.k0) AS __d0 ON a.k IS NOT DISTINCT FROM __d0.k0``, for engines
    that plan equality-correlated scalar subqueries only in some places (DataFusion: not in a
    ``JOIN ... ON``, not nested inside another correlated subquery, not correlated through ``<=``).

    The result equals the original. A scalar subquery is a function of the values of the outer
    columns it reads, so it is computed once for every distinct combination of them (taken from the
    outer block's own sources restricted by the joins and the subquery-free ``WHERE`` conjuncts the
    outer query applies (a conjunct on other correlated scalar subqueries as a copy that is decorrelated in
    turn), and an equality with a column of the enclosing query as a semi-join on that
    query's rows, so a value that raises is not evaluated for rows it filters out; a filter the key
    query cannot apply, such as one on a later join, another comparison with an enclosing column or an
    ``IN``/``EXISTS``/uncorrelated subquery, makes the rewrite decline when the value or a correlated
    predicate holds anything but columns, literals, comparisons, ``AND``/``OR``/``NOT``/``IS``/``IN``
    lists/``BETWEEN``/``LIKE``, ``CASE``/``IF``/``COALESCE`` and the NULL-skipping aggregates (a cast,
    arithmetic or any other function may raise; see ``_NON_RAISING``) by joining the
    subquery's rows on its correlated predicates and aggregating per combination. A combination
    with no matching row would reach the aggregate as one all-NULL row, so every aggregate argument is
    wrapped in ``CASE WHEN marker IS NULL THEN NULL ELSE arg END`` (``SUM``, ``MAX``, ``COUNT(1)`` and
    ``COUNT(DISTINCT x)`` then see no row) and ``COUNT(*)`` counts the marker; the combination
    aggregates to NULL, or 0 for a count, as the original does over no rows. Aggregates that keep NULL
    inputs (``ARRAY_AGG``, ``JSON_ARRAYAGG``) are not gated, so a subquery using one is left alone.
    ClickHouse needs
    ``join_use_nulls = 1`` for the unmatched marker to be NULL. Outer rows join to their combination
    with ``IS NOT DISTINCT FROM``, so a NULL outer value reaches the (empty) NULL combination, and
    each outer row meets exactly one result row, so the outer row count is unchanged. Subqueries it
    reads from other subqueries are decorrelated first, innermost first.

    An engine that cannot hash ``IS NOT DISTINCT FROM`` compares every outer row with every combination.
    ``equal_keys`` joins a key with ``=`` instead where no row can tell the difference: the value is NULL
    over no rows (``MAX``, ``MIN``, ``SUM``, ``AVG``, a ``CAST`` of one, or a ``CASE`` without ``ELSE``
    choosing among them) and a correlated conjunct compares that key and another column with ``=``,
    ``<>``, ``<``, ``<=``, ``>`` or ``>=``, so the NULL combination meets no row and its value is the NULL
    that an unmatched outer row gets. A comparison with any other expression may be TRUE for a NULL key
    (``<> ALL`` of an empty array is). Every other key keeps ``IS NOT DISTINCT FROM``.

    Copying conjuncts on other subqueries multiplies the work: four such conjuncts take 1,248 rewrites,
    and five do not finish in practice. A statement that outgrows ``_MAX_SUBQUERIES`` or ``_MAX_ATTEMPTS``
    is therefore rewritten again from the original without those copies: each key query then applies only the
    filters that depend on no other subquery, and a filter it leaves out counts as one it cannot apply.
    A subquery stays correlated if a filter left out is on a subquery that compares other keys, or
    compares them differently (see ``_needs_filter_copies``), or if an inner join would be left out
    that reads a subquery and may reject rows some other way (see ``_only_sibling_filters``).
    When only an inner join's sibling filters are omitted, ``EXISTS`` excludes all keys if the
    joined table is empty. Every such rewrite removes one correlated subquery and copies none.

    A subquery is rewritten only when it is a plain ``SELECT <aggregate expression> FROM ... WHERE ...``
    (see ``aggregate_correlated_scalar_subqueries`` for non-aggregate values) in a value position,
    correlated through qualified columns of one query block that has no ``GROUP BY``, ``HAVING`` or
    window; the correlation sits in its ``WHERE`` as ``AND`` conjuncts (any comparison, ``OR``
    included); and where it sits in a ``JOIN ... ON``, the outer columns come from the sources before
    that join. Anything else is left alone, so a caller can see what remains.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.
        equal_keys: join a value back with ``=`` where that cannot change a row.

    Returns:
        The rewritten expression.
    """
    original = expression.copy()
    if copy:
        expression, original = original, expression
    if not _decorrelate_all(expression, nest_keys=True, equal_keys=equal_keys):
        restored = original.copy().args
        for key in {*expression.args, *restored}:
            expression.set(key, restored.get(key))
        _decorrelate_all(expression, nest_keys=False, equal_keys=equal_keys)
    return expression


def _decorrelate_all(expression: exp.Expr, nest_keys: bool, equal_keys: bool = False) -> bool:
    """Rewrite every subquery of ``expression`` in place; ``False`` if it grew past the limit.

    Only a run with ``nest_keys`` can outgrow the limit, and it then stops part-way.
    """
    used = sum(
        1
        for table in expression.find_all(exp.TableAlias)
        if table.name.startswith("__d") and table.name[3:].isdigit()
    )
    stays = set() if nest_keys else _needs_filter_copies(expression)
    # Each declined subquery with the closed query block its verdict was read from.
    declined: dict[int, tuple[exp.Subquery, exp.Select | None]] = {}
    # Every subquery in breadth-first order; a rewrite refreshes only the closed block it changed.
    ordered = _subqueries_by_position(expression, expression)
    limit = max(_MAX_SUBQUERIES, _MAX_GROWTH * len(ordered))
    attempts_left = max(_MAX_ATTEMPTS, _MAX_GROWTH * len(ordered))
    hoisted = 0
    progress = True
    while progress:
        progress = False
        closed: dict[int, bool] = {}
        for _, subquery in ordered:
            if (
                id(subquery) in declined
                or id(subquery) in stays
                or not _is_scalar_position(subquery)
                or subquery.args.get("alias")
            ):
                continue
            attempts_left -= 1
            block = _closed_block(subquery, expression, closed)
            parts = _uncorrelated_hoist_parts(subquery)
            room = None if nest_keys else limit - len(ordered)
            if (
                parts is not None
                and id(parts[0].parent) not in stays
                and _hoist_pays_off(subquery, parts[0], room)
            ):
                _hoist_uncorrelated(subquery, f"__u{hoisted}", parts)
                hoisted += 1
            elif _decorrelate_one(subquery, f"__d{used}", room, equal_keys=equal_keys):
                used += 1
            else:
                declined[id(subquery)] = (subquery, block)
                continue
            progress = True
            if block is None:
                declined.clear()
                ordered = _subqueries_by_position(expression, expression)
                break
            affected = {id(block), id(expression)}
            affected.update(id(node) for node in _ancestors_until(block, expression))
            declined = {
                key: (other, read)
                for key, (other, read) in declined.items()
                if read is not None and id(read) not in affected
            }
            _, path = _position(block, expression)
            ordered = sorted(
                [
                    *(entry for entry in ordered if entry[0][1][: len(path)] != path),
                    *_subqueries_by_position(block, expression),
                ],
                key=lambda entry: entry[0],
            )
            break
        if nest_keys and (len(ordered) > limit or attempts_left < 0):
            return False
    return True


def _position(node: exp.Expr, root: exp.Expr) -> tuple[int, tuple[int, ...]]:
    """The depth of ``node`` below ``root`` and its child indexes; sorts in breadth-first order."""
    path = []
    while node is not root:
        parent = t.cast(exp.Expr, node.parent)
        path.append(next(i for i, child in enumerate(parent.iter_expressions()) if child is node))
        node = parent
    return len(path), tuple(reversed(path))


def _subqueries_by_position(
    block: exp.Expr, root: exp.Expr
) -> list[tuple[tuple[int, tuple[int, ...]], exp.Subquery]]:
    return [(_position(subquery, root), subquery) for subquery in block.find_all(exp.Subquery)]


def _closed_block(
    subquery: exp.Subquery, root: exp.Expr, closed: dict[int, bool]
) -> exp.Select | None:
    """The nearest ``SELECT`` around ``subquery`` that reads no column of a query enclosing it.

    Every name the decorrelation resolves for ``subquery`` is defined inside that block, so whether it
    can be rewritten changes only when the block does. ``None`` when no ``SELECT`` up to ``root`` is
    closed. ``closed`` caches the answer per ``SELECT`` while the statement does not change.
    """
    node: exp.Expr = subquery
    while node is not root and node.parent is not None:
        node = node.parent
        if isinstance(node, exp.Select):
            if id(node) not in closed:
                closed[id(node)] = not _external_columns(node)
            if closed[id(node)]:
                return node
    return None


def _hoist_pays_off(subquery: exp.Subquery, body: exp.Select, room: int | None) -> bool:
    """Whether hoisting ``subquery`` lets the correlated subquery around ``body`` be decorrelated.

    Tried on a copy of that correlated subquery, put in its place for the check, so a hoist whose
    enclosing subquery would be declined leaves the statement as it was.
    """
    enclosing = t.cast(exp.Subquery, body.parent)
    index = next(i for i, node in enumerate(enclosing.find_all(exp.Subquery)) if node is subquery)
    trial = enclosing.copy()
    enclosing.replace(trial)
    nested = next(islice(trial.find_all(exp.Subquery), index, None))
    parts = _uncorrelated_hoist_parts(nested)
    pays_off = parts is not None and _decorrelate_one(
        _hoist_uncorrelated(nested, "__u0", parts), "__d0", room, commit=False
    )
    trial.replace(enclosing)
    return pays_off
