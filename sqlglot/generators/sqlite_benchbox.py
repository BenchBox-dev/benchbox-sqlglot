"""
The fork's SQLite generator, layered over upstream's `sqlglot.generators.sqlite.SQLiteGenerator`.

`sqlglot/generators/sqlite.py` ends with one line that imports this module, and the last statement
here rebinds `SQLiteGenerator` in that module to the class defined below, so every importer (the
SQLite dialect included) gets the extended generator. Importing either module first works: the
upstream module is complete before this one reads its names, and this one rebinds on its way out.

The module lives in `sqlglot/generators/` so the compiled build (sqlglotc, which compiles every file
there) compiles it with upstream's class: a native class cannot be subclassed by an interpreted one.
Write it as mypyc requires of a subclass of a native class; for example, a name that a lambda in the
class body needs sits at module level, because a class attribute is an instance slot there.

Everything the fork changes in SQLite output lives here, so a refresh never has to merge it into
upstream's file. The price is that git no longer reports an upstream change to a method or table
entry this module overrides, wraps or copies; `python -m downstream.refresh drift` lists those
changes for every refresh, derived from this file (see `downstream/MAINTAINING.md`).

Copied upstream code is marked `Mirrors upstream <method>` where it is copied.
"""

from __future__ import annotations

import datetime
import re
import typing as t

from sqlglot import exp, generator
from sqlglot.benchbox.extract_parts import epoch_difference
from sqlglot.benchbox.grouping_sets import expand_grouping_sets
from sqlglot.benchbox.moments import SUPPORTED as MOMENT_AGGREGATES, expand_moments, is_expandable
from sqlglot.benchbox.pivot import expand_order_by_all, lower_pivots, reject_pivot_sql
from sqlglot.generators import sqlite as upstream
from sqlglot.generators.sqlite import (
    DATE_PART_FORMATS,
    DATETIME_TYPES,
    SQLiteGenerator as UpstreamSQLiteGenerator,
    _date_delta_operands,
)

EXTRACT_FORMATS = {
    "YEAR": "%Y",
    "MONTH": "%m",
    "DAY": "%d",
    "HOUR": "%H",
    "MINUTE": "%M",
    "SECOND": "%S",
    "DOW": "%w",
}
DATE_PARTS = {"YEAR", "MONTH", "DAY"}
TRUNC_FORMATS = {
    "YEAR": "%Y-01-01 00:00:00",
    "MONTH": "%Y-%m-01 00:00:00",
    "DAY": "%Y-%m-%d 00:00:00",
    "HOUR": "%Y-%m-%d %H:00:00",
    "MINUTE": "%Y-%m-%d %H:%M:00",
    "SECOND": "%Y-%m-%d %H:%M:%S",
}


_DATE_TEXT = re.compile(r"(\d{1,4})-(\d{1,2})-(\d{1,2})")
_TIMESTAMP_TEXT = re.compile(
    r"(\d{1,4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2})(\.\d+)?)?"
)


def _canonical_date(text: str) -> str | None:
    """``text`` as ``YYYY-MM-DD`` when it is a valid date written with unpadded fields, else ``None``."""
    match = _DATE_TEXT.fullmatch(text.strip())
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    try:
        datetime.date(year, month, day)
    except ValueError:
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def _canonical_timestamp(text: str) -> str | None:
    """``text`` as ``YYYY-MM-DD[ HH:MM:SS[.f]]`` when it is a valid date or timestamp, else ``None``."""
    date = _canonical_date(text)
    if date is not None:
        return date
    match = _TIMESTAMP_TEXT.fullmatch(text.strip())
    if not match:
        return None
    year, month, day, hour, minute = (int(part) for part in match.groups()[:5])
    second = int(match.group(6) or 0)
    try:
        datetime.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None
    fraction = match.group(7) or ""
    return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}{fraction}"


def _moments_sql(self: SQLiteGenerator, expression: exp.Expr) -> str:
    if is_expandable(expression):
        return self.sql(expand_moments(expression))
    self.unsupported(
        f"SQLite has no {type(expression).__name__.upper()}; only a plain aggregate is expanded"
    )
    return self.function_fallback_sql(t.cast(exp.Func, expression))


def _global_having_to_subquery(expression: exp.Expr) -> exp.Expr:
    if not isinstance(expression, exp.Select):
        return expression

    group = expression.args.get("group")
    having = expression.args.get("having")
    if (
        group is None
        or having is None
        or len(group.expressions) != 1
        or not isinstance(group.expressions[0], exp.Tuple)
        or group.expressions[0].expressions
        or any(group.args.get(key) for key in ("all", "grouping_sets", "cube", "rollup", "totals"))
        or any(
            expression.args.get(key)
            for key in ("order", "limit", "offset", "distinct", "qualify", "windows", "into")
        )
        or any(isinstance(projection, exp.Star) for projection in expression.expressions)
        or any(projection.find(exp.Window) for projection in expression.expressions)
    ):
        return expression

    names: list[str] = []
    inner = expression.copy()
    inner.set("group", None)
    inner.set("having", None)
    projections: list[exp.Expr] = []
    for position, projection in enumerate(inner.expressions):
        if isinstance(projection, exp.Alias) and projection.alias:
            name = projection.alias
        else:
            name = f"_col_{position}"
            projection = exp.alias_(projection, name)
        names.append(name)
        projections.append(projection)
    flag = "_having"
    while flag in names:
        flag += "_"
    projections.append(exp.alias_(having.this.copy(), flag))
    inner.set("expressions", projections)
    return (
        exp.select(*(exp.column(name) for name in names))
        .from_(exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier("_global"))))
        .where(exp.column(flag))
    )


def _date_delta_base(expression: exp.Expr) -> exp.Expr | None:
    operands = _date_delta_operands(expression)
    return operands[0] if operands else None


# Module level on purpose: as a class attribute it becomes an instance slot in the compiled build
# and the lambda in TRANSFORMS fails there with "'getset_descriptor' object is not callable".
_UPSTREAM_SELECT = UpstreamSQLiteGenerator.TRANSFORMS[exp.Select]


class SQLiteGenerator(UpstreamSQLiteGenerator):
    # SQLite's indexed-column grammar (CREATE INDEX) has no NULLS FIRST/LAST
    # clause, so index key definitions drop the null ordering ORDER BY keeps.
    INDEX_NULL_ORDERING_SUPPORTED = False
    # Upstream's DayOfWeek generation reads this (the attribute is unused before it): SQLite
    # counts weekdays from Sunday = 0 in STRFTIME('%w'), and has no DAY_OF_WEEK function
    DAYOFWEEK_ZERO_BASED = True

    TRANSFORMS = {
        **{
            kind: sql
            for kind, sql in UpstreamSQLiteGenerator.TRANSFORMS.items()
            if kind
            not in (
                exp.DateStrToDate,
                exp.EQ,
                exp.GT,
                exp.GTE,
                exp.LT,
                exp.LTE,
                exp.NEQ,
                exp.TimeStrToTime,
            )
        },
        exp.Pivot: reject_pivot_sql,
        **{kind: _moments_sql for kind in MOMENT_AGGREGATES},
        exp.Select: lambda self, e: _UPSTREAM_SELECT(self, _global_having_to_subquery(e)),
    }

    @staticmethod
    def _explicit_integer(node: exp.Expr | None) -> bool:
        """
        Whether `node` is integer-valued by its own syntax: an integer literal, a CAST to an
        integer type, or arithmetic over them.
        """
        while isinstance(node, (exp.Paren, exp.Neg)):
            node = node.this
        if isinstance(node, exp.Literal):
            return node.is_int
        if isinstance(node, exp.Cast):
            return node.to.is_type(*exp.DataType.INTEGER_TYPES)
        if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Mod, exp.IntDiv, exp.Div)):
            if isinstance(node, exp.Div) and not node.args.get("typed"):
                return False
            return SQLiteGenerator._explicit_integer(
                node.this
            ) and SQLiteGenerator._explicit_integer(node.expression)
        return False

    @staticmethod
    def _real_valued(node: exp.Expr | None) -> bool:
        """Whether SQLite evaluates `node` to REAL by its own syntax."""
        while isinstance(node, (exp.Paren, exp.Neg)):
            node = node.this
        if isinstance(node, exp.Literal):
            return node.is_number and not node.is_int
        if isinstance(node, exp.Cast):
            return node.to.is_type(*exp.DataType.REAL_TYPES)
        if isinstance(node, exp.Avg):
            return True
        if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Mod)):
            return SQLiteGenerator._real_valued(node.this) or SQLiteGenerator._real_valued(
                node.expression
            )
        if isinstance(node, exp.Div):
            # A division is REAL unless it is an explicit integer division (see div_sql).
            return not SQLiteGenerator._truncating_division(node)
        return False

    @staticmethod
    def _truncating_division(expression: exp.Div) -> bool:
        if not expression.args.get("typed"):
            return False
        # SQLite divides two INTEGER values with truncation, and a column or aggregate that
        # looks decimal can still hold INTEGER storage, so without a schema only operands that
        # are integer by syntax (literals, CASTs to an integer type) keep the source's
        # truncating division; `2020 / 3` from PostgreSQL stays 673.
        return SQLiteGenerator._explicit_integer(
            expression.this
        ) and SQLiteGenerator._explicit_integer(expression.expression)

    def _exact_quotients(self, expression: exp.Div) -> None:
        # `binary` writes directly nested divisions (a / b / c) without calling div_sql for the
        # inner ones, so the whole chain is resolved here, innermost first.
        for operand in (expression.this, expression.expression):
            if isinstance(operand, exp.Div):
                self._exact_quotients(operand)
        # A source `/` that may truncate integers (typed) writes a quotient SQLite computes
        # exactly: the dividend becomes REAL unless an operand already is REAL or both operands
        # are integer by syntax (integer literals, CASTs to an integer type), which keep the
        # source's truncating division.
        if (
            expression.args.get("typed")
            and not self._truncating_division(expression)
            and not self._real_valued(expression.this)
            and not self._real_valued(expression.expression)
        ):
            expression.set(
                "this",
                exp.Cast(this=expression.this, to=exp.DataType.build(exp.DType.DOUBLE)),
            )

    def div_sql(self, expression: exp.Div) -> str:
        self._exact_quotients(expression)
        return super().div_sql(expression)

    def _annotated(self, node: exp.Expr) -> exp.Expr:
        if node.type or any(
            isinstance(inner, exp.Binary)
            and (inner.args.get("this") is None or inner.args.get("expression") is None)
            for inner in node.walk()
        ):
            # A binary operator missing an operand (a fragment parsed with errors ignored) is
            # left untyped: the annotator logs it and moves on, but a compiled build raises a
            # TypeError reading the missing operand.
            return node
        from sqlglot.optimizer.annotate_types import annotate_types

        return annotate_types(node.copy(), dialect=self.dialect, overwrite_types=False)

    def _strftime_input(self, node: exp.Expr, date_ok: bool) -> bool:
        # SQLite keeps temporal values as text, which STRFTIME reads for a column or
        # expression of unknown type and for a DATE. A CAST to TIMESTAMP yields a
        # number instead, so a value typed as anything else is not lowered.
        node = self._annotated(node)
        return (
            not node.type
            or node.is_type(exp.DType.UNKNOWN)
            or (date_ok and node.is_type(exp.DType.DATE))
        )

    def extract_sql(self, expression: exp.Extract) -> str:
        part = expression.name.upper()
        value = expression.expression
        if (
            part in ("DOY", "DAYOFYEAR", "QUARTER")
            and not expression.args.get("date_part")
            and value.unnest().is_type(exp.DType.DATE)
        ):
            field: exp.Expr = exp.TimeToStr(
                this=value.copy(), format=exp.Literal.string(DATE_PART_FORMATS[part])
            )
            if part == "QUARTER":
                # Adding 2 to the two-digit month coerces it to an integer before division.
                field = (field + 2) / 3
                field.set("typed", True)
            return self.sql(exp.cast(field, exp.DType.INT, copy=False))
        format_string = EXTRACT_FORMATS.get(part)
        if (
            format_string
            and not expression.args.get("date_part")
            and self._strftime_input(value, part in DATE_PARTS)
        ):
            fractional = part == "SECOND" and expression.meta_get("fractional_extract_seconds")
            return self.sql(
                exp.cast(
                    exp.TimeToStr(
                        this=value.copy(),
                        format=exp.Literal.string("%f" if fractional else format_string),
                    ),
                    exp.DType.DOUBLE if fractional else exp.DType.INT,
                )
            )
        if (epoch := epoch_difference(expression)) and all(
            self._strftime_input(node, False) for node in epoch
        ):
            this, other = (
                exp.cast(
                    exp.TimeToStr(this=node.copy(), format=exp.Literal.string("%s")),
                    exp.DType.INT,
                )
                for node in epoch
            )
            return self.sql(exp.paren(exp.Sub(this=this, expression=other)))

        self.unsupported(
            "SQLite EXTRACT requires a YEAR to SECOND field of an input of unknown type "
            "(YEAR/MONTH/DAY for a DATE) with integer or decimal return semantics"
        )
        return generator.Generator.extract_sql(self, expression)

    def _native_dayofweek_sql(self, expression: exp.DayOfWeek) -> str:
        # Written as EXTRACT(DOW FROM x) so it takes the STRFTIME lowering and its refusal of
        # an operand typed as a number
        return self.sql(exp.Extract(this=exp.var("DOW"), expression=expression.this.copy()))

    def _date_delta_sql(self, expression: exp.Expr, base: exp.Expr, modifier: exp.Expr) -> str:
        # A CURRENT_DATE base is a DATE even in a tree that was not type-annotated.
        if isinstance(base, exp.CurrentDate) and not expression.is_type(
            exp.DType.DATE, exp.DType.DATE32
        ):
            unit, modifiers = self._date_modifiers(expression, modifier)
            function = "DATETIME" if unit in ("HOUR", "MINUTE", "SECOND") else "DATE"
            return self.func(function, base, *modifiers)
        return super()._date_delta_sql(expression, base, modifier)

    def _date_modifiers(
        self, expression: exp.Expr, modifier: exp.Expr
    ) -> tuple[str, list[exp.Expr]]:
        # Mirrors upstream SQLiteGenerator._date_modifiers; the only change is the month-end
        # clamp at the end, which stays supported for a base that cannot overflow.
        unit = expression.args.get("unit")
        # An INTERVAL amount carries its own unit, e.g. DATE_ADD(d, INTERVAL 1 DAY);
        # unwrap it so the unit is not left inside the quoted modifier string.
        if isinstance(modifier, exp.Interval):
            unit = unit or modifier.unit
            modifier = modifier.this

        if isinstance(expression, (exp.Sub, exp.DateSub)):
            modifier = self._negate_date_modifier(modifier)

        # Plural units (e.g. Postgres INTERVAL '2 hours') are valid SQLite modifiers
        unit_name = unit.name.upper().removesuffix("S") if unit else ""
        if unit_name == "WEEK":
            modifier = modifier * 7
            unit = exp.var("DAY")
        elif unit_name == "QUARTER":
            modifier = modifier * 3
            unit = exp.var("MONTH")

        modifier = modifier.unnest()
        if (
            unit
            and not isinstance(modifier, exp.Literal)
            and not (isinstance(modifier, exp.Neg) and modifier.this.is_number)
        ):
            modifier = exp.DPipe(
                this=exp.paren(modifier),
                expression=exp.Literal.string(f" {unit.name}"),
            )
        else:
            value = modifier.name if modifier.is_string else self.sql(modifier)
            modifier = exp.Literal.string(f"{value} {unit.name}" if unit else value)
        modifiers: list[exp.Expr] = [modifier]
        if unit_name in ("MONTH", "QUARTER", "YEAR"):
            # SQLite otherwise rolls overflowing days into the following month.
            if self.dialect.version >= (3, 46):
                modifiers.append(exp.Literal.string("floor"))
            elif not self._month_offset_cannot_overflow(_date_delta_base(expression)):
                self.unsupported(
                    "Clamping month-end interval arithmetic requires SQLite 3.46+ "
                    "unless the base is a DATE literal whose day of month is at most 28"
                )
        return unit_name, modifiers

    @staticmethod
    def _month_offset_cannot_overflow(base: exp.Expr | None) -> bool:
        if base is None:
            return False
        base = base.unnest()
        if isinstance(base, (exp.Cast, exp.TryCast)):
            if not base.is_type(exp.DType.DATE, exp.DType.DATE32):
                return False
        elif not (
            isinstance(base, (exp.Date, exp.TsOrDsToDate, exp.DateStrToDate))
            and not base.args.get("zone")
            and not base.args.get("format")
            and not base.expressions
        ):
            return False
        literal = base.this
        if not (isinstance(literal, exp.Literal) and literal.is_string):
            return False
        date = _canonical_date(literal.name)
        return date is not None and int(date[-2:]) <= 28

    def _date_interval_sql(self, expression: exp.Add | exp.Sub) -> str | None:
        from sqlglot.optimizer.annotate_types import annotate_types

        operands = _date_delta_operands(expression)
        if not operands:
            return None
        base, interval = operands
        unit = interval.text("unit").upper().removesuffix("S")
        typed = annotate_types(base.copy(), dialect=self.dialect, overwrite_types=False)
        if unit not in ("HOUR", "MINUTE", "SECOND") and typed.is_type(exp.DType.DATE):
            # A DATE plus a day-or-larger interval stays a DATE, so it compares correctly
            # with date text, even when the source dialect types the sum as a TIMESTAMP.
            expression = expression.__class__(this=base.copy(), expression=interval.copy())
            expression.type = exp.DType.DATE
        return self._date_delta_sql(expression, base, interval)

    def _is_date(self, node: exp.Expr) -> bool:
        return self._annotated(node).is_type(exp.DType.DATE)

    def _whole_days(self, node: exp.Expr) -> bool:
        node = node.unnest()
        if isinstance(node, exp.Neg):
            node = node.this.unnest()
        if isinstance(node, exp.Literal):
            return node.is_int
        return self._annotated(node).is_type(*exp.DataType.INTEGER_TYPES)

    def _date_integer_sql(self, expression: exp.Add | exp.Sub) -> str | None:
        # SQLite adds numbers to text: '2000-01-01' + 5 is 2005 and a difference of two date
        # texts is a year difference, whereas the source engines count whole days.
        left, right = expression.this, expression.expression
        if self._is_date(left) and self._whole_days(right):
            days = right
        elif isinstance(expression, exp.Add) and self._is_date(right) and self._whole_days(left):
            left, days = right, left
        elif isinstance(expression, exp.Sub) and self._is_date(left) and self._is_date(right):
            return self.datediff_sql(exp.DateDiff(this=left, expression=right, unit=exp.var("DAY")))
        else:
            return None
        # The operand is a DATE, so the offset is one too; typing it keeps DATE() without
        # the unknown-type warning for operands such as CURRENT_DATE.
        offset_class = exp.DateSub if isinstance(expression, exp.Sub) else exp.DateAdd
        offset = offset_class(this=left, expression=days, unit=exp.var("DAY"))
        offset.type = exp.DType.DATE
        return self.sql(offset)

    def add_sql(self, expression: exp.Add) -> str:
        return (
            self._date_interval_sql(expression)
            or self._date_integer_sql(expression)
            or generator.Generator.add_sql(self, expression)
        )

    def sub_sql(self, expression: exp.Sub) -> str:
        return (
            self._date_interval_sql(expression)
            or self._date_integer_sql(expression)
            or generator.Generator.sub_sql(self, expression)
        )

    def interval_sql(self, expression: exp.Interval) -> str:
        self.unsupported("SQLite does not support this INTERVAL expression")
        return super().interval_sql(expression)

    def _truncate_sql(self, expression: exp.DateTrunc | exp.TimestampTrunc) -> str:
        unit = expression.args.get("unit")
        format_string = TRUNC_FORMATS.get(unit.name.upper()) if unit else None
        if (
            format_string
            and not expression.args.get("zone")
            and self._strftime_input(expression.this, True)
        ):
            return self.func("STRFTIME", exp.Literal.string(format_string), expression.this)
        self.unsupported(
            "SQLite date truncation requires a YEAR to SECOND unit, no time zone and an input "
            "of unknown type or a DATE"
        )
        return self.function_fallback_sql(expression)

    def _align_dates_with_truncation(self, *operands: exp.Expr) -> None:
        # A truncation is written as timestamp text ('2020-03-01 00:00:00'), while a DATE is
        # date text ('2020-03-01'); the source engines compare a DATE with a timestamp as the
        # DATE's midnight, but SQLite compares the texts, so equality fails and a range bound
        # on the same day is mis-ordered.
        if not any(isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)) for node in operands):
            return
        for node in operands:
            if not isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)) and self._is_date(node):
                node.replace(exp.Anonymous(this="DATETIME", expressions=[node.copy()]))

    def eq_sql(self, expression: exp.EQ) -> str:
        self._align_operands(expression.this, expression.expression)
        return super().eq_sql(expression)

    def neq_sql(self, expression: exp.NEQ) -> str:
        self._align_operands(expression.this, expression.expression)
        return super().neq_sql(expression)

    def lt_sql(self, expression: exp.LT) -> str:
        self._align_operands(expression.this, expression.expression)
        return super().lt_sql(expression)

    def lte_sql(self, expression: exp.LTE) -> str:
        self._align_operands(expression.this, expression.expression)
        return super().lte_sql(expression)

    def gt_sql(self, expression: exp.GT) -> str:
        self._align_operands(expression.this, expression.expression)
        return super().gt_sql(expression)

    def gte_sql(self, expression: exp.GTE) -> str:
        self._align_operands(expression.this, expression.expression)
        return super().gte_sql(expression)

    def between_sql(self, expression: exp.Between) -> str:
        self._align_operands(expression.this, expression.args["low"], expression.args["high"])
        return generator.Generator.between_sql(self, expression)

    def datetrunc_sql(self, expression: exp.DateTrunc) -> str:
        return self._truncate_sql(expression)

    def timestamptrunc_sql(self, expression: exp.TimestampTrunc) -> str:
        return self._truncate_sql(expression)

    @staticmethod
    def _canonical_literal(node: exp.Expr, timestamp: bool = False) -> exp.Expr:
        # SQLite parses date text only when every field is zero padded, so DATE('1999-5-01')
        # is NULL and '1999-5-01' sorts after '1999-12-01'; the source engines read both.
        # A string that is not a valid date is left for the engine to reject or ignore.
        if isinstance(node, exp.Literal) and node.is_string:
            canonical = (_canonical_timestamp if timestamp else _canonical_date)(node.name)
            if canonical is not None and canonical != node.name:
                return exp.Literal.string(canonical)
        return node

    def _align_date_literals(self, *operands: exp.Expr) -> None:
        # The source engines coerce a string compared with a DATE to a date; SQLite compares
        # the texts, so an unpadded literal must be written in the stored zero-padded form.
        literals = [n for n in operands if isinstance(n, exp.Literal) and n.is_string]
        if not literals:
            return
        if not any(
            self._is_date(n) for n in operands if not any(n is literal for literal in literals)
        ):
            return
        for literal in literals:
            canonical = self._canonical_literal(literal)
            if canonical is not literal:
                literal.replace(canonical)

    def _align_operands(self, *operands: exp.Expr) -> None:
        # Upstream's date/interval coercion runs first: it reads the annotated types, which
        # the literal and truncation alignments below replace.
        self._coerce_date_comparison(*operands)
        self._align_date_literals(*operands)
        self._align_dates_with_truncation(*operands)

    def in_sql(self, expression: exp.In) -> str:
        self._align_date_literals(expression.this, *expression.expressions)
        return super().in_sql(expression)

    def datestrtodate_sql(self, expression: exp.DateStrToDate) -> str:
        return self.sql(self._canonical_literal(expression.this))

    def timestrtotime_sql(self, expression: exp.TimeStrToTime) -> str:
        return self.sql(self._canonical_literal(expression.this, timestamp=True))

    def cast_sql(self, expression: exp.Cast, safe_prefix: str | None = None) -> str:
        if expression.is_type("date"):
            expression.set("this", self._canonical_literal(expression.this))
        elif expression.is_type(*DATETIME_TYPES):
            expression.set("this", self._canonical_literal(expression.this, timestamp=True))
        return super().cast_sql(expression, safe_prefix)

    def preprocess(self, expression: exp.Expr) -> exp.Expr:
        expression = expand_grouping_sets(expression, copy=False)
        expression = lower_pivots(expression, copy=False)
        return super().preprocess(expand_order_by_all(expression, copy=False))


# Rebind upstream's name (see the module docstring); `setattr` keeps type checkers from reading it
# as an assignment to a class.
setattr(upstream, "SQLiteGenerator", SQLiteGenerator)
