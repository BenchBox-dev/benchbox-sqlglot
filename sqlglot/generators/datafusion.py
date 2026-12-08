from __future__ import annotations

from sqlglot import exp, generator
from sqlglot.benchbox.date_literals import DateLiteralPadding
from sqlglot.benchbox.pivot import expand_order_by_all, lower_pivots, reject_pivot_sql
from sqlglot.generators.postgres import PostgresGenerator


def _arg_extreme(expression: exp.Expr) -> exp.Expr:
    """``ARG_MAX(value, key)`` as ``MAX(CASE WHEN key IS NOT NULL AND value IS NOT NULL THEN NAMED_STRUCT('k', key, 'v', value) END)``.

    DataFusion compares structs field by field, so the struct's largest value is the row with the
    largest key (``MIN`` for ``ARG_MIN``); the caller reads field ``v``. The guard drops rows with a
    NULL key or a NULL value, as DuckDB's ``ARG_MAX`` and ``ARG_MIN`` do (``ARG_MAX_NULL`` keeps NULL
    values), so the winner is the row with the extreme key among rows that have both.
    """
    key, value = expression.expression, expression.this
    pair = exp.Anonymous(
        this="NAMED_STRUCT",
        expressions=[exp.Literal.string("k"), key.copy(), exp.Literal.string("v"), value.copy()],
    )
    both_present = exp.and_(
        exp.Not(this=exp.Is(this=key.copy(), expression=exp.null())),
        exp.Not(this=exp.Is(this=value.copy(), expression=exp.null())),
        copy=False,
    )
    guarded = exp.Case(ifs=[exp.If(this=both_present, true=pair)])
    return exp.Max(this=guarded) if isinstance(expression, exp.ArgMax) else exp.Min(this=guarded)


class DataFusionGenerator(DateLiteralPadding, PostgresGenerator):
    PAD_DATE_LITERALS = False
    SUPPORTS_EMPTY_GROUP_BY = False
    EXACT_DIVISION_TYPE = exp.DType.DOUBLE
    # DataFusion binds named placeholders as ``$name`` through ``param_values``.
    NAMED_PLACEHOLDER_TOKEN = "$"
    # ``SELECT * EXCLUDE (col)`` and ``SELECT * EXCEPT (col)`` both run.
    STAR_EXCEPT = "EXCLUDE"

    TRANSFORMS = {
        **PostgresGenerator.TRANSFORMS,
        exp.Pivot: reject_pivot_sql,
        # DataFusion has TRY_CAST, which returns NULL on a failed conversion.
        exp.TryCast: generator.Generator.trycast_sql,
        # DataFusion has no temporary tables, so a temporary table is a plain one.
        exp.TemporaryProperty: lambda *_: "",
    }

    def struct_sql(self, expression: exp.Struct) -> str:
        fields = expression.expressions
        if not any(isinstance(field, (exp.PropertyEQ, exp.Alias)) for field in fields):
            return super().struct_sql(expression)
        arguments: list[exp.Expr] = []
        for index, field in enumerate(fields):
            if isinstance(field, exp.PropertyEQ):
                name, value = field.this.name, field.expression
            elif isinstance(field, exp.Alias):
                name, value = field.alias, field.this
            else:
                name, value = f"c{index}", field
            arguments.extend((exp.Literal.string(name), value))
        return self.func("NAMED_STRUCT", *arguments)

    def preprocess(self, expression: exp.Expr) -> exp.Expr:
        expression = lower_pivots(expression, copy=False)
        expression = self._lower_arg_extremes(expression)
        return super().preprocess(expand_order_by_all(expression, copy=False))

    def _lower_arg_extremes(self, expression: exp.Expr) -> exp.Expr:
        # ARG_MAX and ARG_MIN do not exist; the struct form needs GET_FIELD outside any OVER or FILTER.
        for node in list(expression.find_all(exp.ArgMax, exp.ArgMin)):
            if node.args.get("count"):
                continue
            outer: exp.Expr = node
            while isinstance(outer.parent, (exp.Window, exp.Filter)) and outer.parent.this is outer:
                outer = outer.parent
            extreme = _arg_extreme(node)
            if outer is node:
                inner = extreme
            else:
                node.replace(extreme)
                inner = outer.copy()
            field = exp.Anonymous(this="GET_FIELD", expressions=[inner, exp.Literal.string("v")])
            if outer.parent is None:
                expression = field
            else:
                outer.replace(field)
        return expression

    def argmax_sql(self, expression: exp.ArgMax) -> str:
        # Only an ARG_MAX with a row count reaches here; preprocess lowered the others.
        self.unsupported("DataFusion has no ARG_MAX with a row count")
        return self.function_fallback_sql(expression)

    def argmin_sql(self, expression: exp.ArgMin) -> str:
        self.unsupported("DataFusion has no ARG_MIN with a row count")
        return self.function_fallback_sql(expression)

    def nullsafeeq_sql(self, expression: exp.NullSafeEQ) -> str:
        sql = super().nullsafeeq_sql(expression)
        return f"({sql})" if isinstance(expression.parent, (exp.And, exp.Or, exp.Not)) else sql

    def nullsafeneq_sql(self, expression: exp.NullSafeNEQ) -> str:
        sql = super().nullsafeneq_sql(expression)
        return f"({sql})" if isinstance(expression.parent, (exp.And, exp.Or, exp.Not)) else sql

    def ignorenulls_sql(self, expression: exp.IgnoreNulls) -> str:
        # ``LAST_VALUE(x) IGNORE NULLS OVER (...)``
        return generator.Generator.ignorenulls_sql(self, expression)

    def respectnulls_sql(self, expression: exp.RespectNulls) -> str:
        return generator.Generator.respectnulls_sql(self, expression)

    def star_sql(self, expression: exp.Star) -> str:
        return generator.Generator.star_sql(self, expression)

    def placeholder_sql(self, expression: exp.Placeholder) -> str:
        return generator.Generator.placeholder_sql(self, expression)

    def regexpextract_sql(self, expression: exp.RegexpExtract) -> str:
        # DataFusion has no REGEXP_EXTRACT. REGEXP_MATCH returns the capture groups as a 1-based array
        # and NULL when nothing matches, where REGEXP_EXTRACT returns '' (and NULL for a NULL input).
        group = expression.args.get("group")
        pattern = expression.expression
        number = int(group.name) if isinstance(group, exp.Literal) and group.is_int else 0
        if (
            any(expression.args.get(key) for key in ("position", "occurrence", "parameters"))
            or (group is not None and not (isinstance(group, exp.Literal) and group.is_int))
            or (number == 0 and not pattern.is_string)
        ):
            self.unsupported("DataFusion REGEXP_EXTRACT needs a literal group number and no flags")
            return self.function_fallback_sql(expression)
        if number == 0:
            # Group 0 is the whole match; capturing the whole pattern makes it group 1.
            pattern = exp.Literal.string(f"({pattern.name})")
            number = 1
        subject = self.sql(expression, "this")
        match = self.func("REGEXP_MATCH", expression.this, pattern)
        return f"CASE WHEN {subject} IS NULL THEN NULL ELSE COALESCE({match}[{number}], '') END"
