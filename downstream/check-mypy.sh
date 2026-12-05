#!/bin/sh
# Run CI's mypy style step on both interpreters it covers: the pre-commit `mypy`
# hook (`mypy sqlglot tests`) against the `dev` extras in setup.py, which pick
# mypy >= 2.4 on Python 3.10+ and unpinned (1.x) mypy on Python 3.9.
# Usage: downstream/check-mypy.sh [python-version ...]   (default: 3.11 3.9)
set -u
cd "$(dirname "$0")/.." || exit 2
[ "$#" -gt 0 ] || set -- 3.11 3.9
status=0
for py in "$@"; do
    echo "== mypy on Python $py =="
    uv run --no-project --python "$py" --with-editable '.[dev]' -q mypy sqlglot tests || status=1
done
exit "$status"
