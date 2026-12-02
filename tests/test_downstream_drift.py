import subprocess
import tempfile
import unittest
from pathlib import Path

from downstream import drift

ROOT = Path(__file__).resolve().parents[1]
# The upstream commits of v30.35.0 and v30.36.0, the replay the first drift report was checked on.
V30_35_0 = "324cdefc4abf291f997c8b241f40c0f5444896a5"
V30_36_0 = "e356698c9e1e485d9623589ae438f316f672700b"

UPSTREAM_ONE = """\
LIMIT = 1


def _helper():
    return "a"


class Gen:
    FLAG = True
    TRANSFORMS = {
        exp.A: one,
        exp.B: two,
        exp.C: three,
        exp.D: four,
    }

    def render(self):
        return "r"

    def helper(self):
        return "h"

    def unrelated(self):
        return "u"
"""

# Changes every kind of thing: a watched entry (A), an unwatched one (D), an overridden method
# (render), a called one (helper), an unrelated one, an imported name (LIMIT) and removes `_helper`.
UPSTREAM_TWO = """\
LIMIT = 2


class Gen:
    FLAG = True
    TRANSFORMS = {
        exp.A: one_changed,
        exp.B: two,
        exp.C: three,
        exp.D: four_changed,
    }

    def render(self):
        return "r2"

    def helper(self):
        return "h2"

    def unrelated(self):
        return "u2"
"""

# Changes only what the fork module does not touch.
UPSTREAM_THREE = UPSTREAM_ONE.replace("four", "four_changed").replace('"u"', '"u3"')

FORK_MODULE = """\
from sqlglot.generators.ext import LIMIT, Gen as UpstreamGen, _helper


class Gen(UpstreamGen):
    FLAG = False
    TRANSFORMS = {
        **{k: v for k, v in UpstreamGen.TRANSFORMS.items() if k not in (exp.A,)},
        exp.E: mine,
    }
    _wrapped = UpstreamGen.TRANSFORMS[exp.C]

    def render(self):
        return super().render() + self.helper() + str(LIMIT) + _helper()


class Mixin(UpstreamGen):
    def unrelated(self):
        return "a mixin under another name replaces nothing"
"""


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class TestDrift(unittest.TestCase):
    def repository(self, module=FORK_MODULE, helpers=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.name", "Test Fixture")
        git(root, "config", "user.email", "fixture@example.invalid")
        (root / "sqlglot/generators").mkdir(parents=True)
        (root / "sqlglot/benchbox").mkdir(parents=True)
        (root / "sqlglot/benchbox/ext_generator.py").write_text(module)
        for name, text in (helpers or {}).items():
            (root / name).write_text(text)
        return root

    def commit(self, root, upstream):
        (root / "sqlglot/generators/ext.py").write_text(upstream)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "upstream")
        return git(root, "rev-parse", "HEAD")

    def test_the_overridden_set_is_read_from_the_module_not_listed_by_hand(self):
        [extension] = drift.parse_extension("ext_generator.py", FORK_MODULE)
        self.assertEqual(extension.upstream_path, "sqlglot/generators/ext.py")
        self.assertEqual(extension.upstream_class, "Gen")
        self.assertEqual(extension.members, {"FLAG", "_wrapped", "render"})
        self.assertEqual(extension.calls, {"helper"})
        self.assertEqual(extension.transforms, {"A", "C", "E"})
        self.assertEqual(extension.imports, {"LIMIT", "_helper"})

    def test_a_class_that_does_not_take_the_upstream_name_replaces_nothing(self):
        found = drift.parse_extension("ext_generator.py", FORK_MODULE)
        self.assertEqual([extension.upstream_class for extension in found], ["Gen"])

    def test_the_forks_sqlite_module_is_the_one_extension(self):
        [extension] = drift.extensions(ROOT)
        self.assertEqual(extension.module, "sqlglot/generators/sqlite_benchbox.py")
        self.assertEqual(extension.upstream_path, "sqlglot/generators/sqlite.py")
        self.assertEqual(
            extension.imports, {"DATE_PART_FORMATS", "DATETIME_TYPES", "_date_delta_operands"}
        )
        self.assertLessEqual(
            {"extract_sql", "add_sql", "sub_sql", "between_sql", "cast_sql", "_date_modifiers"},
            extension.members,
        )
        self.assertLessEqual({"EQ", "NEQ", "Select", "Pivot"}, extension.transforms)

    def test_every_kind_of_overridden_name_is_reported(self):
        root = self.repository()
        old = self.commit(root, UPSTREAM_ONE)
        new = self.commit(root, UPSTREAM_TWO)
        found = drift.report(root, old, new)
        self.assertEqual(
            [item.names for item in found],
            [
                ("LIMIT", "_helper"),
                ("Gen.TRANSFORMS[exp.A]",),
                ("Gen.render",),
                ("Gen.helper (called)",),
                ("_helper",),
            ],
        )
        self.assertIn("no longer defined", found[-1].hunk)
        self.assertTrue(all(item.module == "sqlglot/benchbox/ext_generator.py" for item in found))
        text = drift.render(found, "v1", "v2")
        self.assertTrue(text.startswith(drift.HEADING))
        self.assertIn("```diff", text)
        self.assertIn("+LIMIT = 2", text)
        self.assertNotIn("four_changed", text)
        self.assertNotIn("u2", text)

    def test_a_change_outside_the_overridden_names_prints_the_explicit_empty_result(self):
        root = self.repository()
        old = self.commit(root, UPSTREAM_ONE)
        new = self.commit(root, UPSTREAM_THREE)
        self.assertNotEqual(
            git(root, "rev-parse", f"{old}:sqlglot/generators/ext.py"),
            git(root, "rev-parse", f"{new}:sqlglot/generators/ext.py"),
        )
        found = drift.report(root, old, new)
        self.assertEqual(found, [])
        self.assertEqual(
            drift.render(found, "v1", "v3"),
            f"{drift.HEADING}\n\n{drift.EMPTY.format(old='v1', new='v3')}\n",
        )
        self.assertIn("No upstream hunk between v1 and v3", drift.render(found, "v1", "v3"))

    def test_an_upstream_file_that_disappears_is_reported(self):
        root = self.repository()
        old = self.commit(root, UPSTREAM_ONE)
        git(root, "rm", "-q", "sqlglot/generators/ext.py")
        git(root, "commit", "-qm", "upstream drops it")
        found = drift.report(root, old, git(root, "rev-parse", "HEAD"))
        self.assertEqual(len(found), 1)
        self.assertIn("no longer exists", found[0].hunk)

    def test_replay_of_v30_35_0_to_v30_36_0_lists_the_override_hunks(self):
        for commit in (V30_35_0, V30_36_0):
            if subprocess.run(
                ["git", "-C", str(ROOT), "cat-file", "-e", commit + "^{commit}"], check=False
            ).returncode:
                self.skipTest(f"upstream commit {commit} is not in this clone")
        found = drift.report(ROOT, V30_35_0, V30_36_0)
        listed = [(item.hunk.splitlines()[0].split(" @@")[0], item.names) for item in found]
        gen = "SQLiteGenerator"
        self.assertEqual(
            listed,
            [
                ("@@ -30,0 +31,8", ("DATE_PART_FORMATS",)),
                ("@@ -94,0 +103,40", ("_comparison_sql", "_date_delta_operands")),
                (
                    "@@ -187,0 +230,3",
                    tuple(f"{gen}.TRANSFORMS[exp.{kind}]" for kind in ("EQ", "GT", "GTE")),
                ),
                (
                    "@@ -198,0 +244,5",
                    tuple(f"{gen}.TRANSFORMS[exp.{kind}]" for kind in ("LT", "LTE", "NEQ")),
                ),
                ("@@ -336,0 +387,22", (f"{gen}.extract_sql",)),
                ("@@ -341,27 +413", (f"{gen}._date_delta_sql",)),
                ("@@ -390,0 +437,24", (f"{gen}._date_delta_sql", f"{gen}._date_modifiers")),
                ("@@ -404 +474,8", (f"{gen}._date_delta_sql", f"{gen}._date_modifiers")),
                ("@@ -409,5 +484,3", (f"{gen}.add_sql",)),
                ("@@ -417,3 +490,3", (f"{gen}.sub_sql",)),
                (
                    "@@ -437,0 +511,42",
                    (f"{gen}._coerce_date_comparison (called)", f"{gen}.between_sql"),
                ),
            ],
        )

    def test_an_unreadable_revision_is_an_error_not_an_empty_report(self):
        root = self.repository()
        old = self.commit(root, UPSTREAM_ONE)
        for bad in ("v0.0.0-missing", "0" * 40):
            with self.subTest(bad=bad):
                with self.assertRaises(subprocess.CalledProcessError):
                    drift.report(root, bad, old)
                with self.assertRaises(subprocess.CalledProcessError):
                    drift.report(root, old, bad)

    def test_an_upstream_entry_for_a_kind_the_module_writes_with_a_method_is_reported(self):
        module = (
            "from sqlglot.generators.ext import Gen as UpstreamGen\n\n\n"
            "class Gen(UpstreamGen):\n    def div_sql(self, e):\n        return 'x'\n"
        )
        before = "class Gen:\n    TRANSFORMS = {\n        exp.A: one,\n    }\n"
        after = (
            "class Gen:\n    TRANSFORMS = {\n        exp.A: one,\n        exp.Div: new,\n    }\n"
        )
        root = self.repository(module)
        old = self.commit(root, before)
        found = drift.report(root, old, self.commit(root, after))
        self.assertEqual([item.names for item in found], [("Gen.TRANSFORMS[exp.Div]",)])

    def test_a_kind_list_built_by_a_comprehension_is_resolved_from_the_fork_module(self):
        module = (
            "from sqlglot.benchbox.kinds import KINDS\n"
            "from sqlglot.generators.ext import Gen as UpstreamGen\n\n\n"
            "class Gen(UpstreamGen):\n    TRANSFORMS = {**{k: mine for k in KINDS}}\n"
        )
        root = self.repository(
            module, {"sqlglot/benchbox/kinds.py": "KINDS = (exp.Var, exp.Std)\n"}
        )
        [extension] = drift.extensions(root)
        self.assertEqual(extension.transforms, {"Var", "Std"})

    def test_a_helper_behind_a_replaced_entry_is_reported(self):
        module = (
            "from sqlglot.generators.ext import Gen as UpstreamGen\n\n\n"
            "class Gen(UpstreamGen):\n    TRANSFORMS = {k: v for k, v in "
            "UpstreamGen.TRANSFORMS.items() if k != exp.A}\n"
        )
        before = (
            "def _cmp(op):\n    return op\n\n\nclass Gen:\n    TRANSFORMS = {\n"
            '        exp.A: _cmp("="),\n        exp.B: other,\n    }\n'
        )
        root = self.repository(module)
        old = self.commit(root, before)
        found = drift.report(
            root, old, self.commit(root, before.replace("return op", "return op + 1"))
        )
        self.assertEqual([item.names for item in found], [("_cmp",)])

    def test_the_same_revision_on_both_sides_says_there_is_nothing(self):
        found = drift.report(ROOT, "HEAD", "HEAD")
        self.assertEqual(found, [])
        self.assertIn(
            "No upstream hunk between v30.36.0 and v30.36.0",
            drift.render(found, "v30.36.0", "v30.36.0"),
        )


if __name__ == "__main__":
    unittest.main()
