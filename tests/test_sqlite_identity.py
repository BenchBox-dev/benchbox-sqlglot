"""
Identity gate for the fork's SQLite generator.

`tests/fixtures/sqlite_identity.jsonl` records what the SQLite generator wrote, and which
unsupported messages it raised, for every statement of a differential corpus (the sqlglot
identity and optimizer fixtures plus the SQL of the fork's SQLite tests) read as eight dialects,
limited to the cases where the fork's output differs from upstream's own SQLite generator or warns.
Inputs that make upstream's own code raise a different exception class in the compiled build
than in the pure-Python one (a None where a typed operand is expected) are left out, so the test
holds in both builds; `tests/sqlite_differential_corpus.py` lists them. Inputs the fork's own code
handled differently in the two builds are recorded, so each build must write the same result.
The first recording came from the generator as it was patched into upstream's `sqlite.py`, before
the logic moved into `sqlglot/generators/sqlite_benchbox.py`, so this test proves the move changed
no output. It then keeps guarding the module: a refresh that changes what the fork writes fails
here and the change is read, not absorbed.

Rerecord after an intended change, then review the fixture diff line by line:

    python -m tests.test_sqlite_identity --record
"""

from __future__ import annotations

import json
import logging
import sys
import unittest
from pathlib import Path

from sqlglot import ErrorLevel, parse
from sqlglot.dialects.dialect import Dialect

FIXTURE = Path(__file__).parent / "fixtures" / "sqlite_identity.jsonl"


def generate(sql: str, read: str | None, statement: int) -> dict:
    trees = parse(sql, read=read, error_level=ErrorLevel.IGNORE)
    generator = Dialect.get_or_raise("sqlite").generator(unsupported_level=ErrorLevel.IGNORE)
    try:
        written = generator.generate(trees[statement], copy=True)
        unsupported = generator.unsupported_messages
    except Exception as error:  # noqa: BLE001
        written, unsupported = f"EXC {type(error).__name__}{str(error)[:80]}", []
    return {"sql": written, "unsupported": unsupported}


def recorded() -> list[dict]:
    return [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line]


class TestSQLiteIdentity(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger("sqlglot")
        level = logger.level
        logger.setLevel(logging.CRITICAL)
        self.addCleanup(logger.setLevel, level)

    def test_fork_output_matches_the_recording(self):
        cases = recorded()
        self.assertGreater(len(cases), 800)
        differences = []
        for case in cases:
            for result in case["results"]:
                for read in result["reads"]:
                    actual = generate(case["sql"], read, case["statement"])
                    expected = {"sql": result["sql"], "unsupported": result["unsupported"]}
                    if actual != expected:
                        differences.append((read, case["sql"], expected, actual))
        self.assertEqual(
            differences[:5], [], f"{len(differences)} of the recorded cases changed their output"
        )

    def test_operator_missing_an_operand_does_not_raise(self):
        # Fragments such as a strftime format parse to a `%` or `//` with an operand missing. The
        # pure-Python build wrote them; the compiled build used to raise TypeError.
        for sql, read in [("%Y-%m-%d %H:00:00", None), ("SELECT 7 // NULLIF(0, 0)", "postgres")]:
            with self.subTest(sql=sql, read=read):
                self.assertFalse(generate(sql, read, 0)["sql"].startswith("EXC"))


def record() -> None:
    lines = []
    for case in recorded():
        groups: dict[str, dict] = {}
        for result in case["results"]:
            for read in result["reads"]:
                actual = generate(case["sql"], read, case["statement"])
                key = json.dumps(actual)
                groups.setdefault(key, {"reads": [], **actual})["reads"].append(read)
        lines.append(
            json.dumps(
                {
                    "sql": case["sql"],
                    "statement": case["statement"],
                    "results": list(groups.values()),
                },
                ensure_ascii=False,
            )
        )
    FIXTURE.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if "--record" in sys.argv:
        logging.getLogger("sqlglot").setLevel(logging.CRITICAL)
        record()
    else:
        unittest.main()
