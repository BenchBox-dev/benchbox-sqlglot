"""
Differential corpus for the SQLite generator, used to compare the compiled (mypyc) and the
pure-Python builds.

The corpus is every statement of the sqlglot identity and optimizer fixtures plus the string
constants of the SQLite tests, read as eight dialects (the default dialect and seven named ones)
and generated as SQLite. For each (input, read dialect, statement) it records the generated SQL, or
the exception class and message when parsing or generation raises.

Run it once in each build and compare the two result files:

    python -m tests.sqlite_differential_corpus run pure.jsonl      # pure-Python checkout
    python -m tests.sqlite_differential_corpus run compiled.jsonl  # checkout after `make install-devc`
    python -m tests.sqlite_differential_corpus diff pure.jsonl compiled.jsonl

`diff` prints one line per case that differs, as `phase<TAB>read<TAB>pure exception<TAB>compiled
exception<TAB>input`, followed by counts per pair of exception classes.
"""

from __future__ import annotations

import ast
import collections
import json
import logging
import os
import sys
from pathlib import Path

from sqlglot import ErrorLevel, parse
from sqlglot.dialects.dialect import Dialect

from tests.helpers import load_sql_fixture_pairs, load_sql_fixtures

TESTS = Path(__file__).parent
READS = [None, "postgres", "duckdb", "netezza", "sqlite", "mysql", "snowflake", "bigquery"]
SQLITE_TESTS = [
    "dialects/test_sqlite.py",
    "test_sqlite_generator.py",
    "test_sqlite_idioms_execution.py",
]


def corpus() -> list[str]:
    inputs: dict[str, None] = {}
    for sql in load_sql_fixtures("identity.sql"):
        inputs[sql] = None
    for name in sorted(os.listdir(TESTS / "fixtures" / "optimizer")):
        if name.endswith(".sql"):
            for _, sql, expected in load_sql_fixture_pairs(f"optimizer/{name}"):
                inputs[sql] = None
                inputs[expected] = None
    for name in SQLITE_TESTS:
        for node in ast.walk(ast.parse((TESTS / name).read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.strip()
            ):
                inputs[node.value] = None
    return list(inputs)


def attempt(sql: str, read: str | None, statement: int | None) -> dict:
    """Parse `sql` as `read` and generate SQLite for one statement; capture any exception."""
    phase = "parse"
    try:
        trees = parse(sql, read=read, error_level=ErrorLevel.IGNORE)
        if statement is None:
            return {"count": len(trees)}
        phase = "generate"
        generator = Dialect.get_or_raise("sqlite").generator(unsupported_level=ErrorLevel.IGNORE)
        written = generator.generate(trees[statement], copy=True)
        return {"output": written}
    except Exception as error:  # noqa: BLE001
        return {"phase": phase, "exc": type(error).__name__, "message": str(error)[:200]}


def run(out: Path) -> None:
    logging.getLogger("sqlglot").setLevel(logging.CRITICAL)
    lines = []
    for sql in corpus():
        for read in READS:
            counted = attempt(sql, read, None)
            if "exc" in counted:
                lines.append({"sql": sql, "read": read, "statement": None, **counted})
                continue
            for statement in range(counted["count"]):
                lines.append(
                    {
                        "sql": sql,
                        "read": read,
                        "statement": statement,
                        **attempt(sql, read, statement),
                    }
                )
    out.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8"
    )
    print(f"{len(lines)} generations, {sum('exc' in line for line in lines)} raised")


def load(path: str) -> dict[tuple, dict]:
    rows = (json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines())
    return {(r["sql"], r["read"], r["statement"]): r for r in rows}


def diff(pure_path: str, compiled_path: str) -> None:
    pure, compiled = load(pure_path), load(compiled_path)
    pairs: collections.Counter = collections.Counter()
    for key in pure.keys() | compiled.keys():
        p, c = pure.get(key, {}), compiled.get(key, {})
        if p.get("exc") and c.get("exc") and p["exc"] != c["exc"]:
            sql, read, _ = key
            print("\t".join([p["phase"], str(read), p["exc"], c["exc"], repr(sql)]))
            pairs[(p["phase"], p["exc"], c["exc"])] += 1
        elif p != c:
            print(f"OTHER DIFFERENCE {key!r}: pure={p!r} compiled={c!r}")
    for (phase, p_exc, c_exc), count in pairs.most_common():
        print(f"{count}\t{phase}\tpure={p_exc}\tcompiled={c_exc}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["run"]:
        run(Path(sys.argv[2]))
    elif sys.argv[1:2] == ["diff"]:
        diff(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)
