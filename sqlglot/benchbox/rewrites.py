"""Engine-neutral expression rewrites maintained by the BenchBox fork.

Rewrites take and return expressions, so the caller picks the read and write
dialects. Every gate (which column, which table) is an argument.
"""

from __future__ import annotations

import math
import re
import typing as t
from decimal import Context, Decimal, DecimalException, Inexact

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect, DialectType

E = t.TypeVar("E", bound=exp.Expr)

# Fold only short sums: at most this many literals per folded expression.
_MAX_LEAVES = 4
# Fold only when the exact result and the double-precision result agree to this
# distance. A larger gap means the double result is the meaningful one.
_NOISE = 1e-12
_NUMBER = re.compile(r"\d{1,6}(?:\.\d{1,6})?|\.\d{1,6}")
_COMPARISONS = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)


def fold_between_literal_arithmetic(expression: E, copy: bool = True) -> E:
    """Replace literal-only ``+``/``-`` bounds and comparison operands with their exact decimal value.

    Engines that evaluate decimal literals as binary floating point (SQLite
    ``REAL``, ClickHouse ``Float64``) turn
    ``col BETWEEN 0.06 - 0.01 AND 0.06 + 0.01`` into
    ``col BETWEEN 0.049999999999999996 AND 0.06999999999999999``, which drops
    rows equal to a bound. Folding the bounds to ``0.05`` and ``0.07`` restores
    the exact decimal result. The rewrite applies to every table and column:
    it folds each ``BETWEEN`` bound and each operand of ``=``, ``<>``, ``<``,
    ``<=``, ``>``, ``>=`` and ``IS NOT DISTINCT FROM`` that is a literal-only sum or
    difference.

    An expression qualifies when it is a sum or difference of at most four
    decimal literals (up to six integer and six fractional digits, optionally
    negated) whose exact decimal result and double-precision result agree to
    within ``1e-12``. A comparison operand is folded when the two differ. The
    qualifying bounds of a ``BETWEEN`` are folded together when at least one of
    them differs, so ``0.07 - 0.01 AND 0.07 + 0.01`` becomes ``0.06 AND 0.08``.
    A ``BETWEEN`` or comparison whose double results already equal the exact
    values, and anything else (division, multiplication, non-literal terms,
    longer sums, values outside the noise band), is left untouched.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()

    context = Context(prec=60, traps=[Inexact])
    leaves = 0

    def evaluate(node: exp.Expr) -> tuple[Decimal, float] | None:
        nonlocal leaves
        node = node.unnest()
        if isinstance(node, exp.Neg):
            value = evaluate(node.this)
            return None if value is None else (-value[0], -value[1])
        if isinstance(node, exp.Literal):
            leaves += 1
            if leaves > _MAX_LEAVES or not node.is_number or not _NUMBER.fullmatch(node.name):
                return None
            return Decimal(node.name), float(node.name)
        if isinstance(node, (exp.Add, exp.Sub)):
            left, right = evaluate(node.this), evaluate(node.expression)
            if left is None or right is None:
                return None
            try:
                if isinstance(node, exp.Add):
                    return context.add(left[0], right[0]), left[1] + right[1]
                return context.subtract(left[0], right[0]), left[1] - right[1]
            except DecimalException:
                return None
        return None

    def plan(node: exp.Expr) -> tuple[Decimal, bool] | None:
        nonlocal leaves
        if not isinstance(node.unnest(), (exp.Add, exp.Sub)):
            return None
        leaves = 0
        value = evaluate(node)
        if value is None:
            return None
        exact, real = value
        if not math.isfinite(real) or abs(real - float(exact)) > _NOISE:
            return None
        return exact, real != float(exact)

    def replace(node: exp.Expr, exact: Decimal) -> None:
        literal = exp.Literal.number(format(abs(exact), "f"))
        node.replace(exp.Neg(this=literal) if exact < 0 else literal)

    for node in list(expression.find_all(exp.Between, *_COMPARISONS)):
        if isinstance(node, exp.Between):
            operands = [node.args["low"], node.args["high"]]
        else:
            operands = [node.this, node.expression]
        plans = [(operand, plan(operand)) for operand in operands]
        if isinstance(node, exp.Between):
            fold_all = any(p is not None and p[1] for _, p in plans)
            chosen = [(operand, p) for operand, p in plans if p is not None and fold_all]
        else:
            chosen = [(operand, p) for operand, p in plans if p is not None and p[1]]
        for operand, p in chosen:
            replace(operand, p[0])
    return expression


def date_integer_arithmetic_to_interval(
    expression: E,
    date_columns: t.Iterable[str],
    copy: bool = True,
) -> E:
    """Rewrite ``date_column +/- <integer>`` into ``date_column +/- INTERVAL '<integer>' DAY``.

    Netezza adds and subtracts a number of days with a plain integer. Other
    engines, such as PostgreSQL when the column is a timestamp or DataFusion
    for any date, need an explicit day interval. Only the pattern
    ``<date column> + <integer literal>`` or ``<date column> - <integer literal>``
    is rewritten; the integer must be the whole right operand, so
    ``d + 5 * 2`` and ``d - n`` are left untouched, as is any expression whose
    left operand is not one of the named columns.

    Which columns hold dates is data the caller owns, for example from a schema.

    Args:
        expression: the expression to rewrite.
        date_columns: names (case-insensitive, qualifier ignored) of the columns
            known to hold dates.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    column_names = {name.lower() for name in date_columns}
    if copy:
        expression = expression.copy()
    if not column_names:
        return expression

    for node in list(expression.find_all(exp.Add, exp.Sub)):
        column, days = node.this, node.expression
        if (
            isinstance(column, exp.Column)
            and column.name.lower() in column_names
            and isinstance(days, exp.Literal)
            and days.is_int
        ):
            node.set(
                "expression", exp.Interval(this=exp.Literal.string(days.name), unit=exp.var("DAY"))
            )
    return expression


def mark_date_columns(
    expression: E,
    date_columns: t.Iterable[str],
    copy: bool = True,
    timestamp_columns: t.Iterable[str] = (),
) -> E:
    """Record which columns hold dates or timestamps, so a generator that needs types can use them.

    SQLite keeps dates as text, so ``d_date + 5`` adds 5 to a number read from the text
    and ``DATE_TRUNC('month', d) = date_col`` compares a timestamp text with a date text.
    The SQLite generator writes the intended whole-day offsets and comparisons only for
    operands it knows to be dates. Presto and Trino do not convert a string literal compared
    with a date or timestamp column, so their generators cast such literals only for operands
    they know to be temporal. Without a schema that knowledge is these column sets. Source
    engines that need no type are unaffected, and the marking lives on the tree, so pass the
    returned expression (not its SQL text) to the generator.

    Which columns hold dates and timestamps is data the caller owns, for example from a schema.

    Args:
        expression: the expression to mark.
        date_columns: names (case-insensitive, qualifier ignored) of the columns known
            to hold dates.
        copy: mark a copy instead of mutating ``expression``.
        timestamp_columns: names (case-insensitive, qualifier ignored) of the columns known
            to hold timestamps.

    Returns:
        The expression with every matching column typed ``DATE`` or ``TIMESTAMP``.
    """
    types = {name.lower(): "timestamp" for name in timestamp_columns}
    types.update({name.lower(): "date" for name in date_columns})
    if copy:
        expression = expression.copy()
    for column in expression.find_all(exp.Column):
        kind = types.get(column.name.lower())
        if kind is not None:
            column.type = exp.DataType.build(kind)
    return expression


def _division_form(dialect: DialectType) -> str:
    from sqlglot.dialects.bigquery import BigQuery
    from sqlglot.dialects.clickhouse import ClickHouse
    from sqlglot.dialects.databricks import Databricks
    from sqlglot.dialects.snowflake import Snowflake

    resolved = Dialect.get_or_raise(dialect)
    if isinstance(resolved, (BigQuery, Databricks)):
        return "function"
    if isinstance(resolved, Snowflake):
        return "nullif"
    if isinstance(resolved, ClickHouse):
        return "nullif_skip_literals"
    raise ValueError(
        f"safe_division supports bigquery, snowflake, databricks and clickhouse, not {dialect!r}"
    )


def _is_zero_guard(node: exp.Expr) -> bool:
    node = node.unnest()
    if not isinstance(node, exp.Nullif):
        return False
    zero = node.expression
    return isinstance(zero, exp.Literal) and zero.is_number and zero.name in {"0", "0.0"}


def _is_nonzero_number(node: exp.Expr) -> bool:
    node = node.unnest()
    if isinstance(node, exp.Neg):
        node = node.this.unnest()
    return isinstance(node, exp.Literal) and node.is_number and Decimal(node.name) != 0


def nullif_zero_divisors(expression: E, columns: t.Iterable[str], copy: bool = True) -> E:
    """Make a division by one of the named columns return NULL instead of failing on zero.

    ``a / CAST(pmc AS DECIMAL(15, 4))`` becomes ``a / NULLIF(CAST(pmc AS DECIMAL(15, 4)), 0)`` for every
    division whose divisor is, once parentheses and casts are removed, an unqualified or qualified
    column named in ``columns`` (compared case-insensitively). PostgreSQL, ClickHouse, SQL Server and
    other engines raise on a zero divisor; DuckDB and SQLite return NULL, so the rewrite gives every
    engine the same answer. A divisor that is already ``NULLIF(x, 0)`` or that wraps one is left alone.

    The rewrite changes results (an error becomes NULL), so it is opt-in and takes the columns as an
    argument: nothing else is guarded. Unlike ``safe_division`` it works for every dialect.

    Args:
        expression: the expression to rewrite.
        columns: column names whose use as a divisor is guarded.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    names = {column.lower() for column in columns}
    if copy:
        expression = expression.copy()
    for node in expression.find_all(exp.Div):
        divisor = node.expression
        if _is_zero_guard(divisor):
            continue
        bare = divisor.unnest()
        while isinstance(bare, exp.Cast):
            bare = bare.this.unnest()
        if isinstance(bare, exp.Column) and bare.name.lower() in names:
            node.set("expression", exp.Nullif(this=divisor, expression=exp.Literal.number(0)))
    return expression


def safe_division(expression: E, dialect: DialectType, copy: bool = True) -> E:
    """Make every ``/`` return NULL instead of failing or producing infinity on a zero divisor.

    The form depends on the dialect the expression is written in:

    * ``bigquery`` and ``databricks``: ``a / b`` becomes ``SAFE_DIVIDE(a, b)`` and
      ``TRY_DIVIDE(a, b)`` respectively (both are ``exp.SafeDivide``).
    * ``snowflake``: ``a / b`` becomes ``a / NULLIF(b, 0)``; a divisor that is already
      ``NULLIF(x, 0)`` is left alone.
    * ``clickhouse``: ``a / b`` becomes ``a / NULLIF(b, 0)``, which also covers the
      ``Nullable(Decimal(p, s))`` divisors ClickHouse rejects at zero; a non-zero numeric
      literal divisor and a divisor that is already ``NULLIF(x, 0)`` are left alone.

    The rewrite changes results (a zero divisor yields NULL), so it is opt-in: nothing
    calls it unless the caller asks. Any other dialect raises ``ValueError``.

    Args:
        expression: the expression to rewrite.
        dialect: the dialect the expression is written in and will be generated for.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    form = _division_form(dialect)
    if copy:
        expression = expression.copy()
    for node in reversed(list(expression.find_all(exp.Div, bfs=False))):
        divisor = node.expression
        if form == "function":
            replacement = exp.SafeDivide(this=node.this, expression=divisor)
            if node is expression:
                return replacement  # type: ignore[return-value]
            node.replace(replacement)
        elif not (
            _is_zero_guard(divisor)
            or (form == "nullif_skip_literals" and _is_nonzero_number(divisor))
        ):
            node.set("expression", exp.Nullif(this=divisor, expression=exp.Literal.number(0)))
    return expression


def _deduplicate_select(select: exp.Select) -> None:
    selects = select.expressions
    if any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and e.is_star) for e in selects):
        return

    def output_name(node: exp.Expr) -> str:
        if isinstance(node, (exp.Alias, exp.Column)):
            return node.output_name
        return ""

    totals: dict[str, int] = {}
    for node in selects:
        name = output_name(node).lower()
        if name:
            totals[name] = totals.get(name, 0) + 1
    repeated = {name for name, total in totals.items() if total > 1}
    if not repeated:
        return

    ordering: list[exp.Expr] = []
    for key in ("order", "group"):
        clause = select.args.get(key)
        if clause:
            ordering.extend(clause.expressions)
    if any(
        not column.table and column.name.lower() in repeated
        for node in ordering
        for column in node.find_all(exp.Column)
    ):
        return

    seen: dict[str, int] = {}
    for node in list(selects):
        name = output_name(node)
        if name.lower() not in repeated:
            continue
        seen[name.lower()] = seen.get(name.lower(), 0) + 1
        if seen[name.lower()] == 1:
            continue
        new_name = f"{name}_{seen[name.lower()]}"
        if isinstance(node, exp.Alias):
            node.set(
                "alias", exp.to_identifier(new_name, quoted=node.args["alias"].args.get("quoted"))
            )
        else:
            node.replace(exp.alias_(node.copy(), new_name))


def _is_set_operand(select: exp.Select) -> bool:
    parent = select.parent
    while isinstance(parent, exp.Subquery):
        parent = parent.parent
    return isinstance(parent, exp.SetOperation)


def deduplicate_output_aliases(expression: E, nested: bool = True, copy: bool = True) -> E:
    """Suffix repeated output names of ``SELECT`` projections as ``name_2``, ``name_3``...

    Spark and Databricks reject or mis-resolve a query whose projection names two
    columns alike once it feeds a ``CREATE TABLE AS`` or an outer query. In each
    ``SELECT`` the first occurrence keeps its name (case-insensitive); later ones are
    aliased, and a plain column that needs a new name gains an alias. A ``SELECT`` is left
    unchanged when its projection contains ``*``, or when an unqualified column of its
    ``ORDER BY`` or ``GROUP BY`` names a repeated output (renaming could change what it
    resolves to). Operands of ``UNION``, ``INTERSECT`` and ``EXCEPT`` are never renamed,
    since the first operand names the result.

    Args:
        expression: the expression to rewrite.
        nested: also rewrite ``SELECT`` statements in subqueries, CTEs and DML sources;
            when false only ``expression`` itself, if it is a ``SELECT``, is rewritten.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    selects = expression.find_all(exp.Select) if nested else [expression]
    for select in list(selects):
        if isinstance(select, exp.Select) and not _is_set_operand(select):
            _deduplicate_select(select)
    return expression


def _is_cte_reference(table: exp.Table) -> bool:
    name = table.name.lower()
    node: exp.Expr = table
    while node.parent is not None:
        parent = node.parent
        if isinstance(parent, exp.With):
            for cte in parent.expressions:
                if cte is node:
                    if parent.args.get("recursive") and cte.alias_or_name.lower() == name:
                        return True
                    break
                if cte.alias_or_name.lower() == name:
                    return True
        elif isinstance(parent, exp.Query) and node is not parent.args.get("with_"):
            with_ = parent.args.get("with_")
            if with_ and any(cte.alias_or_name.lower() == name for cte in with_.expressions):
                return True
        node = parent
    return False


def unqualified_tables(expression: exp.Expr) -> list[exp.Table]:
    """Return the ``Table`` nodes that name a table without a schema or catalog.

    Names that resolve to a CTE visible at the reference (an earlier sibling of the same
    ``WITH``, or any CTE of an enclosing query's ``WITH``) are skipped, as are table
    functions. The nodes belong to ``expression`` and are in depth-first order, so a caller
    holding a dataset or project can qualify them in place with ``table.set("db", ...)``.

    Args:
        expression: the expression to scan.

    Returns:
        Every unqualified, non-CTE table node, duplicates included.
    """
    return [
        table
        for table in expression.find_all(exp.Table, bfs=False)
        if isinstance(table.this, exp.Identifier)
        and not table.db
        and not table.catalog
        and not _is_cte_reference(table)
    ]


def flag_comparisons_to_boolean(
    expression: E,
    columns: t.Iterable[str],
    use_is: bool = False,
    copy: bool = True,
) -> E:
    """Rewrite ``flag = 1``, ``flag = 0`` and their inequalities into boolean comparisons.

    Schemas that store flags as ``BOOLEAN`` can arrive with query text that
    compares them with ``1`` and ``0``, which engines with a strict boolean type reject.
    ``flag = 1`` becomes ``flag = TRUE`` (or ``flag IS TRUE`` with ``use_is``) and
    ``flag = 0`` becomes ``flag = FALSE`` (``flag IS FALSE``). ``flag <> 1`` (or ``!=``)
    becomes ``flag <> TRUE`` (``flag IS FALSE``) and ``flag <> 0`` becomes ``flag <> FALSE``
    (``flag IS TRUE``): a NULL flag stays unmatched, as in the integer comparison.
    The literal may be on either side; only the integers 0 and 1 are rewritten.

    Args:
        expression: the expression to rewrite.
        columns: names (case-insensitive, qualifier ignored) of the flag columns.
        use_is: emit ``IS TRUE`` / ``IS FALSE`` instead of ``= TRUE`` / ``= FALSE``.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    column_names = {name.lower() for name in columns}
    if copy:
        expression = expression.copy()
    if not column_names:
        return expression

    for node in list(expression.find_all(exp.EQ, exp.NEQ)):
        column, literal = node.this, node.expression
        if isinstance(literal, exp.Column):
            column, literal = literal, column
        if (
            isinstance(column, exp.Column)
            and column.name.lower() in column_names
            and isinstance(literal, exp.Literal)
            and literal.is_int
            and literal.name in {"0", "1"}
        ):
            value = exp.Boolean(this=literal.name == "1")
            column = column.copy()
            if isinstance(node, exp.NEQ):
                node.replace(
                    exp.Is(this=column, expression=exp.Boolean(this=not value.this))
                    if use_is
                    else exp.NEQ(this=column, expression=value)
                )
            else:
                node.replace(
                    exp.Is(this=column, expression=value)
                    if use_is
                    else exp.EQ(this=column, expression=value)
                )
    return expression


def expand_group_by_aliases(
    expression: E,
    input_columns: t.Iterable[str] = (),
    copy: bool = True,
    *,
    source_columns: t.Mapping[str, t.Iterable[str]] | None = None,
) -> E:
    """Replace a ``GROUP BY`` reference to a ``SELECT`` alias with the aliased expression.

    DuckDB, ClickHouse and others let ``GROUP BY day_part`` name an output alias; Presto and
    Trino resolve ``GROUP BY`` names against input columns only and reject the query. An
    unqualified ``GROUP BY`` column is expanded only when it is not an input column and an
    alias of the same ``SELECT`` names it, so a name that is both an input column and an
    alias keeps meaning the column, as it does in DuckDB. Input columns are the output names
    of derived tables and CTEs in scope, plus ``input_columns`` for base tables, whose
    columns are unknown without a schema. Aliases of aggregates and window functions are never
    expanded.

    Args:
        expression: the expression to rewrite.
        input_columns: flat, case-insensitive base-table names for callers without a mapping.
        copy: rewrite a copy instead of mutating ``expression``.
        source_columns: case-insensitive mapping from base-table names (including any
            SQL qualifiers, not relation aliases) to their columns. When supplied, this
            replaces ``input_columns``. A source with unknown columns prevents expansion
            in its scope.

    Returns:
        The rewritten expression.
    """
    from sqlglot.optimizer.scope import Scope, traverse_scope

    known = {name.lower() for name in input_columns} if source_columns is None else set()
    by_table = (
        {
            table.lower(): {name.lower() for name in columns}
            for table, columns in source_columns.items()
        }
        if source_columns is not None
        else None
    )
    if copy:
        expression = expression.copy()
    for scope in traverse_scope(expression):
        select = scope.expression
        group = select.args.get("group") if isinstance(select, exp.Select) else None
        if not group:
            continue
        aliases: dict[str, exp.Expr] = {}
        for projection in select.expressions:
            if isinstance(projection, exp.Alias) and not projection.this.find(
                exp.AggFunc, exp.Window
            ):
                aliases.setdefault(projection.alias.lower(), projection.this)
        if not aliases:
            continue
        inputs = set(known)
        for _, source in scope.selected_sources.values():
            if isinstance(source, Scope) and isinstance(source.expression, exp.Query):
                if by_table is None:
                    inputs.update(name.lower() for name in source.expression.named_selects)
                else:
                    projections = source.expression.selects
                    if any(projection.is_star for projection in projections):
                        break
                    inputs.update(
                        (
                            source.outer_columns[i]
                            if i < len(source.outer_columns)
                            else projection.alias_or_name
                        ).lower()
                        for i, projection in enumerate(projections)
                    )
            elif by_table is not None:
                columns = (
                    by_table.get(".".join(part.name for part in source.parts).lower())
                    if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
                    else None
                )
                if columns is None:
                    break
                inputs.update(columns)
        else:
            for column in list(group.find_all(exp.Column)):
                name = column.name.lower()
                if (
                    column.table
                    or name in inputs
                    or name not in aliases
                    or column.find_ancestor(exp.Select) is not select
                ):
                    continue
                column.replace(aliases[name].copy())
    return expression


def backslash_group_references_to_dollar(expression: E, copy: bool = True) -> E:
    """Rewrite ``\\N`` group references in ``REGEXP_REPLACE`` replacements as ``$N``.

    ClickHouse, DuckDB and PostgreSQL write a group reference in the replacement as
    ``\\1``; Presto and Trino (Java regular expressions) write ``$1`` and read ``\\1`` as
    a literal ``1``, so the translated query returns different strings without an error.
    In each string-literal replacement, ``\\N`` becomes ``$N``, PostgreSQL's whole-match ``\\&``
    becomes ``$0``, an escaped backslash stays escaped and a literal ``$`` is escaped as ``\\$``.
    Other replacements are unchanged, so the caller applies this only when the source dialect
    uses backslash references.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for node in expression.find_all(exp.RegexpReplace):
        replacement = node.args.get("replacement")
        if not (isinstance(replacement, exp.Literal) and replacement.is_string):
            continue
        text, out, index = replacement.this, [], 0
        while index < len(text):
            char = text[index]
            following = text[index + 1] if index + 1 < len(text) else ""
            if char == "\\" and following.isdigit():
                out.append(f"${following}")
                index += 2
            elif char == "\\" and following == "&":
                out.append("$0")
                index += 2
            elif char == "\\" and following:
                out.append(char + following)
                index += 2
            elif char == "$":
                out.append("\\$")
                index += 1
            else:
                out.append(char)
                index += 1
        node.set("replacement", exp.Literal.string("".join(out)))
    return expression


def round_inputs_to_decimal(expression: E, copy: bool = True) -> E:
    """Cast the input of every ``ROUND`` to an unconstrained ``DECIMAL``.

    ``ROUND`` on a double rounds half away from zero in DuckDB (``ROUND(2.5)`` is 3) but
    half to even on PostgreSQL (2), and PostgreSQL has no ``ROUND(double precision, integer)``
    at all. The PostgreSQL generator casts the input of a two-argument ``ROUND`` only when the
    type annotator knows it is a double, so ``ROUND(delay, 2)`` over an unknown ``DOUBLE`` column
    is an error there and no ``ROUND`` with one argument is cast. PostgreSQL rounds ``numeric`` half away from zero and accepts a scale, so ``ROUND(CAST(x AS DECIMAL), n)``
    gives the DuckDB answer for every value that is a decimal tie.

    Use it for engines where a bare ``DECIMAL`` is arbitrary precision, such as the PostgreSQL
    family. Do not use it for engines whose bare ``DECIMAL`` has a default scale: DuckDB's is
    ``DECIMAL(18,3)`` and would truncate the value. A double is converted to ``numeric`` through
    its shortest decimal form, so a value such as ``0.285`` rounds to ``0.29`` where a DuckDB
    double, whose binary value is just below the tie, gives ``0.28``.

    An input that is already a cast to a decimal type is left alone, so the rewrite is idempotent.

    Args:
        expression: the expression to rewrite.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    for node in list(expression.find_all(exp.Round)):
        operand = node.this
        if isinstance(operand, exp.Cast) and operand.to.is_type(exp.DType.DECIMAL):
            continue
        node.set("this", exp.cast(operand, exp.DType.DECIMAL, copy=False))
    return expression


def _table_function_name(node: exp.Table) -> str | None:
    this = node.this
    if isinstance(this, exp.Anonymous):
        return this.name.lower()
    if isinstance(this, exp.Func):
        return this.sql_name().lower()
    return None


def replace_table_function(
    expression: E,
    function: str,
    table: str,
    expected: int | None = None,
    copy: bool = True,
) -> E:
    """Replace every call of a table function in a ``FROM`` or ``JOIN`` with a named table.

    ``FROM read_csv($path, delim = '|', columns = {...}) AS r`` becomes ``FROM staged AS r``:
    the caller loads the file into ``staged`` by other means (an engine whose reader differs,
    or a client that parses the file) and the query reads the table. The call's alias is kept;
    its arguments are dropped, so the table must carry the columns the call would have
    produced. ``function`` is matched by name, case-insensitively, whether the dialect parses
    it to a typed node (``READ_CSV``) or leaves it anonymous (``read_xml_objects``).

    Args:
        expression: the expression to rewrite.
        function: name of the table function.
        table: replacement table name; ``schema.table`` and ``catalog.schema.table`` are allowed.
        expected: when set, raise ``ValueError`` unless exactly this many calls were replaced.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    wanted = function.lower()
    replaced = 0
    for node in list(expression.find_all(exp.Table)):
        if _table_function_name(node) != wanted:
            continue
        replacement = exp.to_table(table)
        alias = node.args.get("alias")
        if alias:
            replacement.set("alias", alias.copy())
        for key in ("joins", "pivots", "sample"):
            if node.args.get(key):
                replacement.set(key, node.args[key])
        if node.parent is None:
            expression = replacement  # type: ignore[assignment]
        else:
            node.replace(replacement)
        replaced += 1
    if expected is not None and replaced != expected:
        raise ValueError(f"Expected {expected} call(s) of {function}, replaced {replaced}")
    return expression


def _referenced_cte_names(node: exp.Expr, names: set[str]) -> set[str]:
    return {
        table.name.lower()
        for table in node.find_all(exp.Table)
        if not table.db and table.name.lower() in names
    }


def _cte_is_read(with_: exp.With, name: str) -> bool:
    """Whether a sibling CTE or the query that owns the ``WITH`` reads the CTE ``name``."""
    for other in with_.expressions:
        if other.alias_or_name.lower() != name and _referenced_cte_names(other.this, {name}):
            return True
    owner = with_.parent
    if owner is None:
        return False
    for key, child in owner.args.items():
        if key == "with_":
            continue
        for node in child if isinstance(child, list) else [child]:
            if isinstance(node, exp.Expr) and _referenced_cte_names(node, {name}):
                return True
    return False


def replace_cte(
    expression: E,
    name: str,
    table: str,
    columns: t.Iterable[str] | None = None,
    copy: bool = True,
) -> E:
    """Replace the body of a named CTE with ``SELECT * FROM <table>``.

    The CTE keeps its name and position, so later CTEs and the main query read it unchanged.
    CTEs that only the old body read are removed, since the replacement reads none of them
    (a ``WITH actions AS (... read_xml_objects(...)), fields AS (... FROM actions)`` becomes
    ``WITH fields AS (SELECT * FROM staged)``). Use it when the caller supplies the rows of
    a CTE, for example parsed outside the engine.

    Args:
        expression: the expression to rewrite.
        name: CTE name, matched case-insensitively. Raises ``ValueError`` if no CTE has it.
        table: table to read in its place.
        columns: when set, project these columns in this order instead of ``*``.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    wanted = name.lower()
    found = [cte for cte in expression.find_all(exp.CTE) if cte.alias_or_name.lower() == wanted]
    if not found:
        raise ValueError(f"No CTE named {name!r}")
    for cte in found:
        with_ = t.cast(exp.With, cte.parent)
        siblings = {sibling.alias_or_name.lower() for sibling in with_.expressions}
        candidates = _referenced_cte_names(cte.this, siblings - {wanted})
        projections: list[exp.Expression] = (
            [exp.column(column) for column in columns] if columns else [exp.Star()]
        )
        cte.set("this", exp.select(*projections).from_(exp.to_table(table)))
        # Drop what only the replaced body read, then what only that read, and so on.
        while candidates:
            orphans = {candidate for candidate in candidates if not _cte_is_read(with_, candidate)}
            candidates = set()
            for orphan in orphans:
                dropped = next(c for c in with_.expressions if c.alias_or_name.lower() == orphan)
                candidates |= _referenced_cte_names(dropped.this, siblings - {orphan, wanted})
                dropped.pop()
    return expression


_DEFINING_PARENTS = (exp.Create, exp.Insert, exp.Drop, exp.Alter, exp.TruncateTable, exp.Describe)


def retarget_tables(expression: E, tables: t.Mapping[str, str], copy: bool = True) -> E:
    """Rename tables, wherever the statement names them, to the tables of a mapping.

    Every ``Table`` node whose name is a key of ``tables`` (case-insensitive; a schema or
    catalog qualifier is kept) is renamed, whether it is read, written or created: the
    statements of a step then run against copies of the tables they touch. A name that a CTE
    of the statement defines is left alone. A table read, updated or deleted from without an
    alias that the statement's columns qualify by the old name (``Prospect.AgencyID``) gets that
    old name as its alias, so those references keep resolving.

    Args:
        expression: the expression to rewrite.
        tables: old table name to new table name.
        copy: rewrite a copy instead of mutating ``expression``.

    Returns:
        The rewritten expression.
    """
    if copy:
        expression = expression.copy()
    mapping = {old.lower(): new for old, new in tables.items()}
    if not mapping:
        return expression
    qualifiers = {
        column.table.lower() for column in expression.find_all(exp.Column) if column.table
    }
    for node in list(expression.find_all(exp.Table)):
        old = node.this
        if not isinstance(old, exp.Identifier) or old.name.lower() not in mapping:
            continue
        if not node.db and _is_cte_reference(node):
            continue
        keeps_name = (
            not node.args.get("alias")
            and old.name.lower() in qualifiers
            and not isinstance(node.parent, _DEFINING_PARENTS)
        )
        node.set("this", exp.Identifier(this=mapping[old.name.lower()], quoted=old.quoted))
        if keeps_name:
            node.set("alias", exp.TableAlias(this=old.copy()))
    return expression


def _conjuncts(node: exp.Expr) -> list[exp.Expr]:
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    if isinstance(node, exp.Paren) and isinstance(node.this, exp.And):
        return _conjuncts(node.this)
    return [node]


def _rebuild_columns(
    spec: t.Mapping[str, str | None] | t.Sequence[str],
) -> list[tuple[str, str | None]]:
    if isinstance(spec, t.Mapping):
        return list(spec.items())
    return [(name, None) for name in spec]


# Set on a rebuild whose query returns the table's columns in table order, so that
# ``rebuild_table_keeping_definition`` may insert it by position.
TABLE_COLUMN_ORDER = "bb_table_column_order"


def update_to_rebuild(
    expression: E,
    columns: t.Mapping[str, t.Mapping[str, str | None] | t.Sequence[str]],
    copy: bool = True,
    dialect: str = "",
) -> E:
    """Rewrite an ``UPDATE`` into ``CREATE OR REPLACE TABLE ... AS SELECT`` of the whole table.

    For engines whose ``UPDATE`` is missing, unsafe or cannot plan its subqueries. The table is
    rebuilt: every row is selected, and a row the ``UPDATE`` matches takes the new value of each
    column it sets (``CASE WHEN <matched> THEN <value> ELSE <column> END``). With ``FROM``, the
    source (its joins included) becomes a ``LEFT JOIN`` of a derived table that carries the
    referenced source columns and a ``TRUE`` marker; each ``col IN (subquery)`` conjunct of the
    ``WHERE`` becomes a ``LEFT JOIN`` of the subquery's distinct non-NULL values, so no subquery
    is left in the select list. Any other statement is returned unchanged.

    The rebuilt table is a new table: its constraints, defaults and column types are not
    inherited. Columns the statement does not set are selected as they are; ``columns`` maps
    each table to its columns in table order, either a list of names or a mapping of name to
    a type, which casts the rebuilt value of a column the statement sets.

    Preconditions, checked where the statement shows them and otherwise the caller's:

    * ``WHERE`` is a conjunction. Its ``IN (subquery)`` conjuncts must be uncorrelated, test
      only target columns and select one column; other conjuncts may mention the target and
      the ``FROM`` sources.
    * Columns of a ``FROM`` source are qualified by its alias; an unqualified column is a
      column of the target.
    * Each target row matches at most one source row, as an ``UPDATE ... FROM`` requires to be
      well defined; more would repeat the row.
    * ``SET`` has plain ``col = value`` assignments; no ``RETURNING``, ``ORDER BY`` or ``LIMIT``.

    Args:
        expression: the expression to rewrite.
        columns: table name (case-insensitive) to its columns, in table order.
        copy: rewrite a copy instead of mutating ``expression``.
        dialect: the write dialect. Doris rejects a column list on a derived table's alias
            (``AS __s(__k)``), so for ``doris`` the subquery names its own column instead.

    Returns:
        The ``CREATE OR REPLACE TABLE`` statement, or ``expression`` for any other statement.

    Raises:
        ValueError: when the statement or the column mapping is outside the preconditions.
    """
    if not isinstance(expression, exp.Update):
        return expression.copy() if copy else expression
    update = expression.copy()
    for key in ("returning", "order", "limit", "joins", "with_"):
        if update.args.get(key):
            raise ValueError(f"UPDATE with {key} cannot be rebuilt")
    target = update.this
    if not isinstance(target, exp.Table) or not isinstance(target.this, exp.Identifier):
        raise ValueError("UPDATE target must be a table")
    target_alias = target.alias_or_name
    spec = None
    for table_name, table_columns in columns.items():
        if table_name.lower() == target.name.lower():
            spec = _rebuild_columns(table_columns)
    if spec is None:
        raise ValueError(f"No columns given for table {target.name!r}")
    known = {name.lower() for name, _ in spec}

    assigned: dict[str, exp.Expr] = {}
    for item in update.expressions:
        if not isinstance(item, exp.EQ) or not isinstance(item.this, exp.Column):
            raise ValueError("UPDATE SET must be plain col = value assignments")
        name = item.this.name.lower()
        if name not in known:
            raise ValueError(f"Column {item.this.name!r} is not a column of {target.name!r}")
        assigned[name] = item.expression

    source_aliases: set[str] = set()
    from_ = update.args.get("from_")
    derived_select: exp.Select | None = None
    if from_ is not None:
        source = from_.this.copy()
        joins = source.args.pop("joins", None) or []
        source_aliases = {source.alias_or_name.lower()} | {
            join.this.alias_or_name.lower() for join in joins
        }
        derived_select = exp.select(exp.alias_(exp.true(), "__m")).from_(source)
        if joins:
            derived_select.set("joins", joins)

    projected: dict[tuple[str, str], str] = {}

    def map_sources(node: exp.Expr) -> exp.Expr:
        def visit(inner: exp.Expr) -> exp.Expr:
            if isinstance(inner, exp.Column) and inner.table.lower() in source_aliases:
                key = (inner.table.lower(), inner.name.lower())
                if key not in projected:
                    projected[key] = f"{inner.table}__{inner.name}"
                    derived_select.select(  # type: ignore[union-attr]
                        exp.alias_(exp.column(inner.name, table=inner.table), projected[key]),
                        copy=False,
                    )
                return exp.column(projected[key], table="__u")
            if (
                isinstance(inner, exp.Column)
                and not inner.table
                and not inner.find_ancestor(exp.Select)
            ):
                return exp.column(inner.this.copy(), table=target_alias)
            return inner

        return node.transform(visit, copy=False)

    matched: list[exp.Expr] = []
    main: list[exp.Expr] = []
    in_joins: list[exp.Join] = []
    where = update.args.get("where")
    for conjunct in _conjuncts(where.this) if where is not None else []:
        query = conjunct.args.get("query") if isinstance(conjunct, exp.In) else None
        if query is None:
            main.append(conjunct)
            continue
        inner = query.this
        if not isinstance(inner, exp.Select) or len(inner.expressions) != 1:
            raise ValueError("IN subquery must be a SELECT of one column")
        for column in conjunct.this.find_all(exp.Column):
            if column.table.lower() in source_aliases:
                raise ValueError("IN subquery must test target columns only")
        for column in inner.find_all(exp.Column):
            if column.table and column.table.lower() == target_alias.lower():
                raise ValueError("IN subquery must not be correlated with the target")
        alias = f"__in{len(in_joins)}"
        source = inner.copy()
        source_columns = [exp.to_identifier("__k")]
        if dialect.lower() == "doris":
            if source.is_star:
                raise ValueError("IN subquery must name its column, not select *")
            projection = source.expressions[0]
            projection.replace(exp.alias_(projection.unalias().copy(), "__k"))
            source_columns = []
        values = (
            exp.select(exp.alias_(exp.true(), "__m"), "__k")
            .distinct()
            .from_(
                exp.Subquery(
                    this=source,
                    alias=exp.TableAlias(this=exp.to_identifier("__s"), columns=source_columns),
                )
            )
            .where(exp.column("__k").is_(exp.null()).not_())
        )
        in_joins.append(
            exp.Join(
                this=exp.Subquery(this=values, alias=exp.TableAlias(this=exp.to_identifier(alias))),
                side="LEFT",
                on=exp.EQ(
                    this=map_sources(conjunct.this.copy()),
                    expression=exp.column("__k", table=alias),
                ),
            )
        )
        matched.append(exp.column("__m", table=alias))

    joins_out: list[exp.Join] = []
    if derived_select is not None:
        condition = exp.and_(*[map_sources(c) for c in main]) if main else exp.true()
        joins_out.append(
            exp.Join(
                this=exp.Subquery(
                    this=derived_select, alias=exp.TableAlias(this=exp.to_identifier("__u"))
                ),
                side="LEFT",
                on=condition,
            )
        )
        matched.insert(0, exp.column("__m", table="__u"))
    else:
        matched = [map_sources(c) for c in main] + matched
    joins_out.extend(in_joins)

    matched_condition = exp.and_(*matched) if matched else None
    values_out = {name: map_sources(value) for name, value in assigned.items()}
    projections: list[exp.Expr] = []
    for name, type_ in spec:
        current = exp.column(name, table=target_alias)
        if name.lower() not in values_out:
            projections.append(current)
            continue
        value = values_out[name.lower()]
        if matched_condition is not None:
            value = exp.Case(
                ifs=[exp.If(this=matched_condition.copy(), true=value)], default=current
            )
        if type_ is not None:
            value = exp.cast(value, exp.DataType.build(type_), copy=False)
        projections.append(exp.alias_(value, name))

    rebuilt = exp.select(*projections).from_(target.copy())
    if joins_out:
        rebuilt.set("joins", joins_out)
    plain_target = target.copy()
    plain_target.set("alias", None)
    result = exp.Create(this=plain_target, kind="TABLE", replace=True, expression=rebuilt)
    result.meta[TABLE_COLUMN_ORDER] = True
    if not copy and expression.parent is not None:
        expression.replace(result)
    return result  # type: ignore[return-value]
