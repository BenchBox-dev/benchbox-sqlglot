"""Drift report: upstream changes inside code that a fork module overrides, wraps or copies.

A fork module under `sqlglot/benchbox/` or `sqlglot/generators/` can extend an upstream class by subclassing it (today
`sqlite_benchbox.py`). Git never reports an upstream change to a method such a module replaces,
because the module lives in a file upstream does not have. This module reads the extension itself
(its AST names every member, `TRANSFORMS` entry and upstream name it uses), reads the upstream
file at two revisions, and lists each hunk of the upstream diff that lands in one of those names.
The result is the refresh's drift report: a reviewer reads each hunk and decides whether the
fork's version still means the same thing.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

HEADING = "## Drift report"
EMPTY = (
    "No upstream hunk between {old} and {new} falls in a method, class attribute or `TRANSFORMS` "
    "entry that a fork module overrides, wraps or copies, or in an upstream name it imports."
)
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
MAX_HUNK_LINES = 60
# Where a fork module that replaces an upstream class can live: `sqlglot/generators` is compiled by
# sqlglotc, which a subclass of a compiled generator must be too, and `sqlglot/benchbox` is not.
EXTENSION_DIRECTORIES = ("sqlglot/benchbox", "sqlglot/generators")


@dataclass
class Extension:
    """What one fork module takes from the upstream class it subclasses."""

    module: str
    upstream_path: str
    upstream_class: str
    members: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    transforms: set[str] = field(default_factory=set)
    imports: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Unit:
    """A top-level statement of the upstream file, or a member or `TRANSFORMS` entry of its class.

    `uses` is, for a `TRANSFORMS` entry, the names its value refers to (`_comparison_sql` in
    `exp.EQ: _comparison_sql("=")`).
    """

    name: str
    start: int
    end: int
    uses: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Finding:
    module: str
    upstream_path: str
    names: tuple[str, ...]
    hunk: str

    def summary(self) -> str:
        return f"{self.upstream_path}: {', '.join(self.names)} ({self.module})"


def computed_kinds(node: ast.AST, fork: dict[str, tuple[str, str]], root: Path | None) -> set[str]:
    """Kinds of a table built by a comprehension over a fork module's tuple of expression classes,
    as in `**{kind: write for kind in SUPPORTED}`: the tuple is read from the fork module."""
    kinds: set[str] = set()
    for child in ast.walk(node):
        if not (
            isinstance(child, ast.comprehension)
            and isinstance(child.iter, ast.Name)
            and child.iter.id in fork
            and root is not None
        ):
            continue
        origin, name = fork[child.iter.id]
        path = root / (origin.replace(".", "/") + ".py")
        if not path.is_file():
            continue
        for statement in ast.parse(path.read_text()).body:
            if isinstance(statement, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in statement.targets
            ):
                kinds |= expression_kinds(statement.value)
    return kinds


def parse_extension(module: str, source: str, root: Path | None = None) -> list[Extension]:
    """The extensions a fork module declares: its subclasses of imported upstream classes."""
    tree = ast.parse(source)
    imported: dict[str, tuple[str, str]] = {}
    fork: dict[str, tuple[str, str]] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and node.module.startswith("sqlglot.")
            and not node.module.startswith("sqlglot.benchbox")
        ):
            for alias in node.names:
                imported[alias.asname or alias.name] = (node.module, alias.name)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and node.module.startswith("sqlglot.benchbox")
        ):
            for alias in node.names:
                fork[alias.asname or alias.name] = (node.module, alias.name)
    found = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        parents = [
            imported[base.id]
            for base in node.bases
            if isinstance(base, ast.Name) and base.id in imported
        ]
        if not parents or parents[0][1] != node.name:
            # Only a class that takes over the upstream class's own name replaces it; a mixin
            # that merely subclasses an upstream class is composed by its users.
            continue
        upstream_module, upstream_class = parents[0]
        extension = Extension(
            module=module,
            upstream_path=upstream_module.replace(".", "/") + ".py",
            upstream_class=upstream_class,
            imports={
                name
                for local, (origin, name) in imported.items()
                if origin == upstream_module and name != upstream_class
            },
        )
        for statement in node.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                extension.members.add(statement.name)
            elif isinstance(statement, ast.Assign):
                extension.members.update(
                    target.id for target in statement.targets if isinstance(target, ast.Name)
                )
                if any(
                    isinstance(target, ast.Name) and target.id == "TRANSFORMS"
                    for target in statement.targets
                ):
                    extension.transforms.update(expression_kinds(statement.value))
                    extension.transforms.update(computed_kinds(statement.value, fork, root))
            elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
                extension.members.add(statement.target.id)
        # Members the module reads from the upstream class without replacing them.
        for child in ast.walk(node):
            if isinstance(child, ast.Attribute) and (
                (isinstance(child.value, ast.Name) and child.value.id in ("self", "cls"))
                or (
                    isinstance(child.value, ast.Call)
                    and isinstance(child.value.func, ast.Name)
                    and child.value.func.id == "super"
                )
            ):
                extension.calls.add(child.attr)
        extension.calls -= extension.members
        # An entry read from upstream's table, `Upstream.TRANSFORMS[exp.Select]`, is wrapped.
        aliases = {local for local, (_, name) in imported.items() if name == upstream_class}
        for child in ast.walk(tree):
            if (
                isinstance(child, ast.Subscript)
                and isinstance(child.value, ast.Attribute)
                and child.value.attr == "TRANSFORMS"
                and isinstance(child.value.value, ast.Name)
                and child.value.value.id in aliases
            ):
                extension.transforms.update(expression_kinds(child.slice))
        # The table as a whole is rebuilt entry by entry (see `transforms`), never compared whole.
        extension.members.discard("TRANSFORMS")
        found.append(extension)
    return found


def expression_kinds(node: ast.AST) -> set[str]:
    """Names `X` of every `exp.X` attribute under `node`."""
    return {
        child.attr
        for child in ast.walk(node)
        if isinstance(child, ast.Attribute)
        and isinstance(child.value, ast.Name)
        and child.value.id == "exp"
    }


def extensions(root: Path) -> list[Extension]:
    found: list[Extension] = []
    for directory in EXTENSION_DIRECTORIES:
        for path in sorted((root / directory).glob("*.py")):
            relative = path.relative_to(root).as_posix()
            found.extend(parse_extension(relative, path.read_text(), root))
    return found


def span(node: ast.stmt) -> tuple[int, int]:
    decorators = getattr(node, "decorator_list", [])
    return min([node.lineno, *(d.lineno for d in decorators)]), node.end_lineno or node.lineno


def target_names(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [t.id for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def units(source: str, upstream_class: str) -> list[Unit]:
    """Line spans of top-level names (`name`), class members (`.name`) and `TRANSFORMS` entries
    (`exp.KIND`) in an upstream file."""
    found: list[Unit] = []
    for node in ast.parse(source).body:
        start, end = span(node)
        for name in target_names(node):
            found.append(Unit(name, start, end))
        if isinstance(node, ast.ClassDef) and node.name == upstream_class:
            for statement in node.body:
                start, end = span(statement)
                for name in target_names(statement):
                    found.append(Unit("." + name, start, end))
                    if name == "TRANSFORMS" and isinstance(statement, (ast.Assign, ast.AnnAssign)):
                        table = statement.value
                        if isinstance(table, ast.Dict):
                            for key, value in zip(table.keys, table.values):
                                if key is not None:
                                    found.append(
                                        Unit(
                                            "exp." + ".".join(sorted(expression_kinds(key))),
                                            key.lineno,
                                            value.end_lineno or value.lineno,
                                            frozenset(
                                                n.id
                                                for n in ast.walk(value)
                                                if isinstance(n, ast.Name)
                                            ),
                                        )
                                    )
    return found


def touched(spans: list[Unit], first: int, count: int) -> set[str]:
    if count <= 0:
        return set()
    last = first + count - 1
    # A hunk's lines can sit inside a member inside a class; the class unit itself is not a name
    # a fork module extends, so only the narrowest-meaning names matter and all overlaps count.
    return {unit.name for unit in spans if unit.start <= last and first <= unit.end}


def resolve(root: Path, revision: str) -> str:
    """The commit `revision` names; a revision git cannot read is an error, never an empty diff."""
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def read(root: Path, commit: str, path: str) -> str | None:
    """The file at a resolved commit, or None when the commit has no such file."""
    present = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{commit}:{path}"],
        capture_output=True,
        check=False,
    )
    if present.returncode:
        return None
    return subprocess.run(
        ["git", "-C", str(root), "show", f"{commit}:{path}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def watched(extension: Extension, name: str, used: frozenset[str] = frozenset()) -> bool:
    if name.startswith("exp."):
        kind = name.removeprefix("exp.")
        # A `TRANSFORMS` entry wins over a `<kind>_sql` method in the generator's dispatch, so an
        # upstream entry for a kind the module writes with a method silences the method.
        return kind in extension.transforms or f"{kind.lower()}_sql" in extension.members
    if name.startswith("."):
        return name[1:] in extension.members or name[1:] in extension.calls
    return name in extension.imports or name in used


def label(extension: Extension, name: str) -> str:
    if name.startswith("exp."):
        return f"{extension.upstream_class}.TRANSFORMS[{name}]"
    if name.startswith("."):
        called = " (called)" if name[1:] in extension.calls else ""
        return f"{extension.upstream_class}.{name[1:]}{called}"
    return name


def trimmed(hunk: str) -> str:
    lines = hunk.rstrip("\n").splitlines()
    if len(lines) <= MAX_HUNK_LINES:
        return "\n".join(lines)
    omitted = len(lines) - MAX_HUNK_LINES
    return "\n".join([*lines[:MAX_HUNK_LINES], f"... {omitted} more lines"])


def findings_for(root: Path, old: str, new: str, extension: Extension) -> list[Finding]:
    before = read(root, old, extension.upstream_path)
    after = read(root, new, extension.upstream_path)

    def finding(names: list[str], hunk: str) -> Finding:
        return Finding(
            extension.module,
            extension.upstream_path,
            tuple(label(extension, name) for name in names),
            hunk,
        )

    if after is None:
        if before is None:
            return []
        return [finding([], f"{extension.upstream_path} no longer exists at {new}")]
    if before is None:
        # A file that is new upstream cannot have changed under the module.
        return []
    old_units = units(before, extension.upstream_class)
    new_units = units(after, extension.upstream_class)
    # Helpers that the entries the module replaces call are what it re-implements.
    used = frozenset(
        name
        for unit in (*old_units, *new_units)
        if unit.name.startswith("exp.") and watched(extension, unit.name)
        for name in unit.uses
        if name != "exp"
    )
    diff = subprocess.run(
        ["git", "-C", str(root), "diff", "-U0", old, new, "--", extension.upstream_path],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found: list[Finding] = []
    marks = list(HUNK.finditer(diff))
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(diff)
        old_start, old_count = int(mark.group(1)), int(mark.group(2) or 1)
        new_start, new_count = int(mark.group(3)), int(mark.group(4) or 1)
        names = touched(old_units, old_start, old_count) | touched(new_units, new_start, new_count)
        hits = sorted(name for name in names if watched(extension, name, used))
        if hits:
            found.append(finding(hits, trimmed(diff[mark.start() : end])))

    def defined(spans: list[Unit]) -> set[str]:
        return {unit.name for unit in spans if not unit.name.startswith(("exp.", "."))}

    gone = sorted((extension.imports & defined(old_units)) - defined(new_units))
    if gone:
        found.append(
            finding(gone, f"{', '.join(gone)} no longer defined in {extension.upstream_path}")
        )
    return found


def report(root: Path, old: str, new: str) -> list[Finding]:
    """Every upstream hunk from revision `old` to `new` inside code a fork module extends.

    The extensions come from the fork's modules in `root`; `old` and `new` are revisions that
    `git` in `root` can read (the manifest's recorded upstream commit and the new tag's commit).
    """
    old, new = resolve(root, old), resolve(root, new)
    found: list[Finding] = []
    for extension in extensions(root):
        found.extend(findings_for(root, old, new, extension))
    return found


def render(found: list[Finding], old_tag: str, new_tag: str) -> str:
    """The refresh pull request section, which always says whether anything was found."""
    if not found:
        return f"{HEADING}\n\n{EMPTY.format(old=old_tag, new=new_tag)}\n"
    parts = [
        HEADING,
        "",
        f"{len(found)} upstream hunk(s) from {old_tag} to {new_tag} fall in code that a fork "
        "module overrides, wraps or copies, or in an upstream name it imports. Git reports no "
        "conflict for them. Read each one and decide whether the fork's version still means the "
        "same thing; this refresh gets a hand review, not the controller's merge.",
        "",
    ]
    for item in found:
        parts += [
            f"### `{item.upstream_path}`: " + ", ".join(f"`{name}`" for name in item.names),
            "",
            f"Extended by `{item.module}`.",
            "",
            "```diff" if item.hunk.startswith("@@") else "```",
            item.hunk,
            "```",
            "",
        ]
    return "\n".join(parts)


def summarize(found: list[Finding]) -> str:
    return "\n".join(item.summary() for item in found)


def main() -> None:
    parser = argparse.ArgumentParser(description="Print the drift report between two upstream tags")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--from", dest="old", required=True, help="old upstream tag or commit")
    parser.add_argument("--to", dest="new", required=True, help="new upstream tag or commit")
    args = parser.parse_args()
    sys.stdout.write(render(report(args.root.resolve(), args.old, args.new), args.old, args.new))


if __name__ == "__main__":
    main()
