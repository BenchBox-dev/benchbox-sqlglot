import json
import subprocess
import unittest
from pathlib import Path

import yaml

from downstream.refresh import RETIRE_SUFFIX, STAGED_DIR, blank_only_hunks

CREDENTIAL_JOBS = {("benchbox-upstream.yml", "publish"), ("benchbox-upstream.yml", "readiness")}
REVIEW_CALLERS = {"review-verdict.yml": "review.yml", "review-gate.yml": "gate.yml"}
REVIEW_CALLER_JOBS = {("review-verdict.yml", "verdict"), ("review-gate.yml", "gate")}
REVIEW_SECRETS = {
    "review-verdict.yml": {
        "REVIEW_APP_ID",
        "REVIEW_APP_PRIVATE_KEY",
        "REVIEW_GATEWAY_TOKEN",
        "REVIEW_GATEWAY_URL",
        "TS_OAUTH_CI_CLIENT_ID",
        "TS_OAUTH_CI_SECRET",
        "TYPESAFE_API_KEY",
        "OPENAI_API_KEY",
    },
    "review-gate.yml": {"REVIEW_APP_ID", "REVIEW_APP_PRIVATE_KEY"},
}


class TestDownstreamContract(unittest.TestCase):
    def test_manifest_source_boundaries(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "downstream" / "patches.json").read_text())
        self.assertEqual(manifest["schema"], 1)
        self.assertEqual(manifest["distribution"], "benchbox-sqlglot")
        self.assertEqual(manifest["import_package"], "benchbox._vendor.sqlglot")
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+\.[1-9]\d*$")
        self.assertEqual(manifest["upstream"]["tag"], "v" + manifest["version"].rsplit(".", 1)[0])
        available = {p["id"] for p in manifest["patches"] if p["status"] == "upstreamed"}
        ids = [p["id"] for p in manifest["patches"]]
        self.assertEqual(len(ids), len(set(ids)))
        owners = {}
        for patch in manifest["patches"]:
            with self.subTest(patch=patch["id"]):
                self.assertRegex(patch["source"], r"^[a-f0-9]{40}$")
                self.assertIn(patch["status"], {"carried", "original", "upstreamed", "excluded"})
                self.assertTrue(patch["tests"])
                self.assertTrue(patch["reason"])
                if patch["status"] in {"carried", "original"}:
                    self.assertTrue(set(patch["depends"]) <= available)
                    self.assertTrue(patch["paths"])
                    self.assertTrue(all((root / path).is_file() for path in patch["paths"]))
                    for path in patch["paths"]:
                        owners.setdefault(path, set()).add(patch["status"])
                    available.add(patch["id"])
                if patch["status"] == "carried":
                    self.assertTrue((root / patch["patch"]).is_file())
                    self.assertIn(patch["upstream_state"], {"offered", "not_offered", "declined"})
                    self.assertTrue(patch.get("upstream_reason", "").strip())
                    links = patch.get("upstream", [])
                    if patch["upstream_state"] == "offered":
                        self.assertTrue(links)
                    for link in links:
                        self.assertRegex(
                            link, r"^https://github\.com/tobymao/sqlglot/(pull|issues)/\d+$"
                        )
                else:
                    self.assertNotIn("upstream_state", patch)
                    self.assertNotIn("upstream_reason", patch)
                if patch["status"] == "original":
                    self.assertNotIn("patch", patch)
                    for path in patch["paths"]:
                        self.assertNotEqual(
                            subprocess.run(
                                [
                                    "git",
                                    "-C",
                                    str(root),
                                    "cat-file",
                                    "-e",
                                    manifest["upstream"]["sha"] + ":" + path,
                                ],
                                capture_output=True,
                            ).returncode,
                            0,
                            f"{path} exists upstream; original entries are limited to new files",
                        )
        self.assertTrue(all(len(kinds) == 1 for kinds in owners.values()))

    def test_carried_patches_have_no_hunks_of_only_blank_lines(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "downstream" / "patches.json").read_text())
        for patch in manifest["patches"]:
            if patch["status"] == "carried":
                with self.subTest(patch=patch["id"]):
                    content = (root / patch["patch"]).read_bytes()
                    self.assertEqual(blank_only_hunks(content), [])

    def test_staged_resolutions_belong_to_carried_patches(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "downstream" / "patches.json").read_text())
        carried = {p["id"] for p in manifest["patches"] if p["status"] == "carried"}
        for staged in sorted((root / STAGED_DIR).glob("*")):
            with self.subTest(staged=staged.name):
                if staged.name.endswith(RETIRE_SUFFIX):
                    self.assertIn(staged.name.removesuffix(RETIRE_SUFFIX), carried)
                    marker = json.loads(staged.read_text())
                    self.assertEqual(set(marker), {"commit", "upstream", "tests", "reason"})
                    self.assertRegex(marker["commit"], r"^[a-f0-9]{40}$")
                    self.assertTrue(marker["upstream"])
                    for link in marker["upstream"]:
                        self.assertRegex(
                            link, r"^https://github\.com/tobymao/sqlglot/(pull|issues)/\d+$"
                        )
                    self.assertTrue(marker["tests"])
                    self.assertTrue(marker["reason"].strip())
                    continue
                self.assertEqual(staged.suffix, ".patch")
                self.assertIn(staged.stem, carried)
                self.assertEqual(blank_only_hunks(staged.read_bytes()), [])

    def test_every_changed_path_has_an_owner(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "downstream" / "patches.json").read_text())
        owned = {
            path
            for entry in manifest["patches"]
            if entry["status"] in {"carried", "original"}
            for path in entry["paths"]
        }
        infrastructure = set()
        for entry in manifest["infrastructure"]:
            with self.subTest(infrastructure=entry["id"]):
                self.assertTrue(entry["reason"])
                self.assertTrue(entry["paths"])
                self.assertTrue(all((root / path).is_file() for path in entry["paths"]))
                self.assertFalse(any((root / path).exists() for path in entry.get("removed", [])))
                infrastructure |= set(entry["paths"]) | set(entry.get("removed", []))
        self.assertFalse(owned & infrastructure)
        changed = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "diff",
                "--name-only",
                "--no-renames",
                manifest["upstream"]["sha"],
                "HEAD",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        unowned = [
            path
            for path in changed
            if path not in owned
            and path not in infrastructure
            and not path.startswith(("downstream/patches/", STAGED_DIR + "/"))
        ]
        self.assertEqual(
            unowned,
            [],
            "Changed files need a carried or original entry, or an infrastructure entry",
        )

    def test_upstream_automation_is_inactive(self):
        root = Path(__file__).resolve().parents[1]
        publishers = []
        for path in (root / ".github" / "workflows").glob("*.yml"):
            with self.subTest(workflow=path.name):
                self.assertNotIn(
                    path.name,
                    {"package-publish.yml", "run-integration-tests.yml", "benchmark-sqlglot.yml"},
                )
                workflow = yaml.safe_load(path.read_text())
                triggers = workflow.get("on", workflow.get(True))
                if path.name in REVIEW_CALLERS:
                    self.assert_review_caller(workflow, REVIEW_CALLERS[path.name])
                else:
                    self.assertNotIn("pull_request_target", triggers)
                for scope in ("contents", "pull-requests"):
                    self.assertNotEqual(workflow.get("permissions", {}).get(scope), "write")
                for name, job in workflow["jobs"].items():
                    for scope in ("contents", "pull-requests"):
                        self.assertNotEqual(job.get("permissions", {}).get(scope), "write")
                    for step in job.get("steps", []):
                        self.assertNotEqual(step.get("with", {}).get("owner"), "fivetran")
                        self.assertNotRegex(
                            step.get("run", ""), r"twine\s+upload|uv\s+publish|git\s+push"
                        )
                        if step.get("uses", "").startswith("pypa/gh-action-pypi-publish@"):
                            publishers.append(path.name)
        self.assertEqual(publishers, [])

    def test_write_capability_is_confined_to_the_controller_publisher(self):
        root = Path(__file__).resolve().parents[1]
        minting = []
        for path in sorted((root / ".github" / "workflows").glob("*.yml")):
            workflow = yaml.safe_load(path.read_text())
            scopes = [workflow.get("permissions") or {}]
            for name, job in workflow["jobs"].items():
                scopes.append(job.get("permissions") or {})
                text = yaml.safe_dump(job)
                uses = [step.get("uses", "") for step in job.get("steps", [])]
                for use in uses:
                    if use.startswith("actions/create-github-app-token@"):
                        minting.append((path.name, name))
                        self.assertRegex(use, r"@[0-9a-f]{40}$")
                if (path.name, name) in REVIEW_CALLER_JOBS:
                    # A review caller passes exactly the Theseus secrets to the pinned reusable workflow.
                    self.assertEqual(set(job.get("secrets", {})), REVIEW_SECRETS[path.name])
                    self.assertNotIn("secrets.", yaml.safe_dump({**job, "secrets": {}}))
                elif (path.name, name) not in CREDENTIAL_JOBS:
                    self.assertNotIn("secrets.", text.replace("secrets.GITHUB_TOKEN", ""))
                if (path.name, name) == ("benchbox-upstream.yml", "readiness"):
                    # The probe is isolated: no plan artifact, no write permission.
                    self.assertFalse(
                        [u for u in uses if u.startswith("actions/download-artifact@")]
                    )
                    self.assertEqual(job.get("permissions"), {"contents": "read"})
            for scope in scopes:
                if isinstance(scope, dict):
                    writes = {key for key, value in scope.items() if value == "write"}
                    allowed = {"actions"} if path.name in REVIEW_CALLERS else set()
                    self.assertLessEqual(writes, allowed, path.name)
        self.assertEqual(minting, [("benchbox-upstream.yml", "publish")])

    def assert_review_caller(self, workflow, callee):
        calls = [job for job in workflow["jobs"].values() if "uses" in job]
        self.assertEqual(len(calls), 1)
        self.assertRegex(
            calls[0]["uses"], rf"^joeharris76/theseus/\.github/workflows/{callee}@[0-9a-f]{{40}}$"
        )
        self.assertEqual(calls[0]["with"]["gated_base"], "main")
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                self.assertNotIn("uses", step)
                self.assertNotRegex(step.get("run", ""), r"git\s+(checkout|clone|fetch)")

    def test_review_caller_check_rejects_plain_and_unpinned_jobs(self):
        workflow = {
            "on": {"pull_request_target": {}},
            "jobs": {"build": {"runs-on": "ubuntu-latest", "steps": [{"run": "make"}]}},
        }
        with self.assertRaises(AssertionError):
            self.assert_review_caller(workflow, "review.yml")
        workflow["jobs"]["build"] = {
            "uses": "joeharris76/theseus/.github/workflows/review.yml@main",
            "with": {"gated_base": "main"},
        }
        with self.assertRaises(AssertionError):
            self.assert_review_caller(workflow, "review.yml")

    def test_upstream_controller_event_and_readiness_wiring(self):
        from downstream.controller import EVENT_WORKFLOWS

        root = Path(__file__).resolve().parents[1]
        workflow = yaml.safe_load((root / ".github/workflows/benchbox-upstream.yml").read_text())
        triggers = workflow.get("on", workflow.get(True))
        run = triggers["workflow_run"]
        self.assertEqual(set(run["workflows"]), EVENT_WORKFLOWS)
        self.assertEqual(run["types"], ["completed"])
        self.assertEqual(run["branches"], ["refresh/upstream-*"])
        jobs = workflow["jobs"]
        gate = " ".join(jobs["prepare"]["if"].split())
        for required in (
            "github.event.workflow_run.event == 'pull_request'",
            "github.event.workflow_run.conclusion == 'success'",
            "github.event.workflow_run.repository.full_name == github.repository",
            "github.event.workflow_run.head_repository.full_name == github.repository",
            "github.ref == 'refs/heads/main'",
        ):
            self.assertIn(required, gate)
        self.assertEqual(jobs["readiness"]["needs"], "prepare")
        self.assertIn("workflow_dispatch", jobs["readiness"]["if"])
        self.assertIn("needs.prepare.outputs.mutate == 'true'", jobs["readiness"]["if"])
        self.assertEqual(set(jobs["publish"]["needs"]), {"prepare", "readiness"})
        self.assertIn("needs.readiness.result == 'success'", jobs["publish"]["if"])
        self.assertIn("vars.BENCHBOX_UPSTREAM_ENABLED == 'true'", jobs["publish"]["if"])

    def test_artifact_ci_is_bounded_and_retained(self):
        root = Path(__file__).resolve().parents[1]
        workflow = yaml.safe_load((root / ".github/workflows/benchbox-candidate.yml").read_text())
        jobs = workflow["jobs"]
        self.assertEqual(
            set(jobs), {"build", "wheel-smoke", "installed-suite", "sdist-coexistence"}
        )
        self.assertEqual(
            jobs["wheel-smoke"]["strategy"]["matrix"]["python"], ["3.11", "3.12", "3.13", "3.14"]
        )
        for name in ("wheel-smoke", "installed-suite", "sdist-coexistence"):
            self.assertEqual(jobs[name]["needs"], "build")
        self.assertTrue(
            any("--full" in step.get("run", "") for step in jobs["installed-suite"]["steps"])
        )
        self.assertTrue(
            any("--sdist" in step.get("run", "") for step in jobs["sdist-coexistence"]["steps"])
        )
        uploads = [
            step
            for step in jobs["build"]["steps"]
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0]["with"]["retention-days"], 30)
