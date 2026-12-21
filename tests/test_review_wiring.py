import json
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CALLERS = ("review-verdict.yml", "review-gate.yml")
USES = re.compile(r"^\s*uses:\s*joeharris76/theseus/\S+@(\S+)\s*$", re.MULTILINE)
REF = re.compile(r"^\s*theseus_ref:\s*(\S+)\s*$", re.MULTILINE)


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects a mapping key repeated at any level, which PyYAML otherwise lets override silently."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


class TestReviewWiring(unittest.TestCase):
    def test_policy_keeps_first_parent_range_verification_on(self):
        # Theseus checks every first-parent commit a lock change adopts only when the trusted policy
        # sets this flag; the downstream checker that did this is being removed, so it must stay on.
        policy = yaml.load((ROOT / ".github" / "review.yml").read_text(), Loader=_UniqueKeyLoader)
        promotion = policy["promotion"]
        self.assertIsInstance(promotion, dict)
        self.assertIs(promotion.get("verify_first_parent_range"), True)

    def test_theseus_pin_is_one_commit(self):
        # Theseus's runtime guard checks theseus_ref against the trusted lock, but it cannot see
        # the uses: ref that called it; this check closes that gap (Theseus hosted-workflows.md).
        lock = json.loads((ROOT / ".github" / "theseus-lock.json").read_text())
        self.assertRegex(lock["workflow_sha"], r"^[0-9a-f]{40}$")
        self.assertEqual(lock["workflow_sha"], lock["source_commit"])
        for name in CALLERS:
            with self.subTest(caller=name):
                text = (ROOT / ".github" / "workflows" / name).read_text()
                self.assertEqual(len(re.findall(r"joeharris76/theseus/", text)), 1)
                self.assertEqual(USES.findall(text), [lock["workflow_sha"]])
                self.assertEqual(REF.findall(text), [lock["workflow_sha"]])

    def test_policy_names_every_wiring_file_as_a_gate_path(self):
        policy = (ROOT / ".github" / "review.yml").read_text()
        gate_paths = re.search(r"^  gate_paths:\n((?:    - .+\n)+)", policy, re.MULTILINE)
        self.assertIsNotNone(gate_paths)
        listed = set(re.findall(r"    - (\S+)", gate_paths.group(1)))
        wiring = {
            ".github/review.yml",
            ".github/review-omp-config.yml",
            ".github/review-guidance.md",
            ".github/theseus-lock.json",
            ".github/theseus-bootstrap.py",
            ".github/soundness-paths.txt",
            ".github/inert-paths.txt",
            *(f".github/workflows/{name}" for name in (*CALLERS, "review-request.yml")),
            "tests/test_review_wiring.py",
            "tests/test_downstream_contract.py",
        }
        self.assertLessEqual(wiring, listed)
        for path in listed:
            self.assertTrue((ROOT / path).is_file(), path)
