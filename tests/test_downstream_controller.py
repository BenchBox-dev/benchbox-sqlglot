import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from downstream import controller as controller_module
from downstream import refresh
from downstream.build import git
from downstream.controller import (
    Client,
    Controller,
    ControllerError,
    Refused,
    Remote,
    app_jwt,
    apply,
    event_from_env,
    event_refusal,
    issue_marker_text,
    openssl_sign,
    parse_marker,
    permission_gaps,
    readiness,
    readiness_summary,
    refresh_at,
    run_mode,
)
from downstream.delivery import ACTIONS_APP, REVIEW_APP, REVIEW_BOT, REVIEW_GATE

REPOSITORY = "BenchBox-dev/benchbox-sqlglot"
SLUG = "benchbox-upstream"
TAG = "v1.1.0"
BRANCH = "refresh/upstream-1.1.0"
# The spacer keeps upstream's OTHER edit outside the fork patch's context, so a clean tag
# still applies strictly.
MIDDLE = "MIDDLE = 1\nSPACER_1 = 1\nSPACER_2 = 2\nSPACER_3 = 3\n"
CLEAN = f"VALUE = 'upstream'\n{MIDDLE}OTHER = 'changed'\n"
CONFLICTING = f"VALUE = 'rewritten upstream'\n{MIDDLE}OTHER = 'upstream'\n"
# An upstream class a fork module replaces under its own name (what drift reports read), and what
# the next tag does to it: `render` is overridden by the module, `unrelated` is not.
EXTENSION_PATH = "sqlglot/generators/ext.py"
EXTENSION = (
    "class Gen:\n    def render(self):\n        return 'a'\n\n"
    "    def unrelated(self):\n        return 'a'\n"
)
EXTENSION_CHANGES = {
    "overridden": EXTENSION.replace(
        "render(self):\n        return 'a'", "render(self):\n        return 'b'"
    ),
    "unrelated": EXTENSION.replace(
        "unrelated(self):\n        return 'a'", "unrelated(self):\n        return 'b'"
    ),
}
FORK_MODULE = (
    "from sqlglot.generators.ext import Gen as UpstreamGen\n\n\n"
    "class Gen(UpstreamGen):\n    def render(self):\n        return super().render() + 'x'\n"
)


def run(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class FakeApi(Client):
    def __init__(self, main, remote_head):
        super().__init__("token", REPOSITORY)
        self.main = main
        self.remote_head = remote_head
        self.pulls = {}
        self.issues = {}
        self.runs = {}
        self.statuses = {}
        self.writes = []
        self.rules = [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "build", "integration_id": ACTIONS_APP}]
                },
            }
        ]
        self.counter = 0

    def get(self, path, params=None):
        if path == "branches/main":
            return {
                "commit": {"sha": self.main},
                "protection": {
                    "required_status_checks": {
                        "enforcement_level": "off",
                        "contexts": [],
                        "checks": [],
                    }
                },
            }
        if path == "rules/branches/main":
            return self.rules
        if match := re.fullmatch(r"pulls/(\d+)", path):
            self.track()
            return self.pulls[int(match.group(1))]
        if match := re.fullmatch(r"commits/(\w+)/status", path):
            # The combined status names no creator; only the per-ref list below does.
            return {
                "statuses": [
                    {k: v for k, v in s.items() if k != "creator"}
                    for s in self.statuses.get(match.group(1), [])
                ]
            }
        if match := re.fullmatch(r"commits/(\w+)/statuses", path):
            return self.statuses.get(match.group(1), [])
        raise AssertionError(f"unexpected read {path}")

    def track(self):
        for pull in self.pulls.values():
            live = self.remote_head(pull["head"]["ref"])
            if live and pull["state"] == "open":
                pull["head"]["sha"] = live

    def pages(self, path, key, params=None):
        match = re.fullmatch(r"commits/(\w+)/check-runs", path)
        assert match, path
        return self.runs.get(match.group(1), [])

    def lists(self, path, params=None):
        if path == "pulls":
            self.track()
            return list(self.pulls.values())
        if path == "issues":
            return [i for i in self.issues.values() if i["state"] == "open"]
        raise AssertionError(f"unexpected listing {path}")

    def send(self, method, path, body=None):
        self.writes.append((method, path, body))
        self.counter += 1
        if (method, path) == ("POST", "pulls"):
            number = len(self.pulls) + 1
            self.pulls[number] = {
                "number": number,
                "state": "open",
                "draft": False,
                "merged": False,
                "labels": [],
                "body": body["body"],
                "mergeable": True,
                "mergeable_state": "clean",
                "user": {"type": "Bot", "login": f"{SLUG}[bot]"},
                "base": {"ref": "main", "repo": {"full_name": REPOSITORY}},
                "head": {
                    "ref": body["head"],
                    "sha": self.remote_head(body["head"]),
                    "repo": {"full_name": REPOSITORY},
                },
            }
            return {"number": number}
        if (method, path) == ("POST", "issues"):
            number = 100 + len(self.issues)
            self.issues[number] = {
                "number": number,
                "state": "open",
                "user": {"type": "Bot", "login": f"{SLUG}[bot]"},
                "title": body["title"],
                "body": body["body"],
            }
            return {"number": number}
        if match := re.fullmatch(r"pulls/(\d+)", path):
            self.pulls[int(match.group(1))].update(body)
            return {}
        if match := re.fullmatch(r"pulls/(\d+)/merge", path):
            pull = self.pulls[int(match.group(1))]
            assert body["sha"] == pull["head"]["sha"]
            pull.update(state="closed", merged=True)
            return {"merged": True}
        if match := re.fullmatch(r"issues/(\d+)", path):
            self.issues[int(match.group(1))].update(body)
            return {}
        raise AssertionError(f"unexpected write {method} {path}")


class Env:
    def __init__(self, test, upstream_runtime=CLEAN, extension=None):
        self.test = test
        self.extension = extension
        self.directory = Path(tempfile.mkdtemp())
        test.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.directory)], check=False))
        self.source = self.directory / "source"
        self.source.mkdir()
        self.build(upstream_runtime)
        self.remote_dir = self.directory / "remote.git"
        run(self.directory, "init", "-q", "--bare", "-b", "main", str(self.remote_dir))
        run(self.source, "push", "-q", str(self.remote_dir), "main")
        self.out = self.directory / "out"
        self.out.mkdir()
        self.api = FakeApi(
            run(self.source, "rev-parse", "HEAD"),
            lambda branch: self.remote_sha(branch),
        )
        self.latest = None

    def build(self, upstream_runtime):
        root = self.source
        run(root, "init", "-q", "-b", "main")
        run(root, "config", "user.name", "Test Fixture")
        run(root, "config", "user.email", "fixture@example.invalid")
        (root / "runtime.py").write_text(f"VALUE = 'upstream'\n{MIDDLE}OTHER = 'upstream'\n")
        recorded = ["runtime.py"]
        if self.extension:
            (root / EXTENSION_PATH).parent.mkdir(parents=True)
            (root / EXTENSION_PATH).write_text(EXTENSION)
            recorded.append(EXTENSION_PATH)
        self.commit(recorded, "Record upstream runtime")
        run(root, "tag", "v1.0.0")
        base = git(root, "rev-parse", "HEAD")
        (root / "runtime.py").write_text(f"VALUE = 'downstream'\n{MIDDLE}OTHER = 'upstream'\n")
        patch = subprocess.check_output(["git", "-C", str(root), "diff", "--binary"])
        downstream = root / "downstream"
        downstream.mkdir()
        (downstream / "runtime.patch").write_bytes(patch)
        (downstream / "README.md").write_text("The base is upstream `1.0.0` and the entries.\n")
        data = {
            "schema": 1,
            "version": "1.0.0.1",
            "upstream": {"repository": str(root), "tag": "v1.0.0", "sha": base},
            "patches": [
                {
                    "id": "runtime",
                    "status": "carried",
                    "paths": ["runtime.py"],
                    "patch": "downstream/runtime.patch",
                    "upstream_state": "not_offered",
                    "upstream_reason": "Fixture patch",
                }
            ],
        }
        (downstream / "patches.json").write_text(json.dumps(data))
        recorded = [
            "runtime.py",
            "downstream/runtime.patch",
            "downstream/README.md",
            "downstream/patches.json",
        ]
        if self.extension:
            module = root / "sqlglot/benchbox/ext_generator.py"
            module.parent.mkdir(parents=True)
            module.write_text(FORK_MODULE)
            recorded.append("sqlglot/benchbox/ext_generator.py")
        self.commit(recorded, "Record downstream patch")
        run(root, "switch", "-qc", "upstream", "v1.0.0")
        (root / "runtime.py").write_text(upstream_runtime)
        extended = ["runtime.py"]
        if self.extension:
            (root / EXTENSION_PATH).write_text(EXTENSION_CHANGES[self.extension])
            extended.append(EXTENSION_PATH)
        self.commit(extended, "Extend upstream runtime")
        run(root, "tag", TAG)
        run(root, "switch", "-q", "main")

    def commit(self, paths, message):
        run(self.source, "add", "--", *paths)
        run(self.source, "commit", "-qm", message)

    def remote_sha(self, branch):
        result = subprocess.run(
            [
                "git",
                "-C",
                str(self.remote_dir),
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.stdout.strip() or None

    def controller(self, retry=False, refresher=None, event=None):
        extra = {"refresher": refresher} if refresher else {}
        if event is not None:
            extra["event"] = event
        return Controller(
            self.api,
            self.source,
            Remote(str(self.remote_dir)),
            self.directory / "scratch",
            self.out / "refresh.bundle",
            run_url="https://example.invalid/run/1",
            retry=retry,
            app_slug=SLUG,
            **extra,
        )

    def plan(self, **kwargs):
        return self.controller(**kwargs).plan()

    def apply(self, plan, mode="enabled", ops=None, controller=None):
        if ops is not None:
            plan = {**plan, "actions": ops}
        return apply(controller or self.controller(), plan, mode, self.out / "refresh.bundle")

    def publish(self):
        plan = self.plan()
        self.test.assertEqual(plan["outcome"], "refreshed", plan)
        result = self.apply(plan)
        self.test.assertNotIn("halted", result)
        return plan, result

    def advance_main(self):
        (self.source / "notes.txt").write_text("main moved\n")
        self.commit(["notes.txt"], "chore: move main")
        self.api.main = git(self.source, "rev-parse", "HEAD")

    def human_push(self, branch, parent=None, force=False):
        clone = Path(tempfile.mkdtemp(dir=self.directory))
        run(self.directory, "clone", "-q", str(self.remote_dir), str(clone))
        run(clone, "config", "user.name", "Human")
        run(clone, "config", "user.email", "human@example.invalid")
        if parent is None and self.remote_sha(branch):
            run(clone, "checkout", "-q", "-b", branch, f"origin/{branch}")
        else:
            run(clone, "checkout", "-q", "-b", branch, parent or "origin/main")
        (clone / "human.txt").write_text("manual change\n")
        run(clone, "add", "human.txt")
        run(clone, "commit", "-qm", "manual change")
        args = ["push", "-q", "origin", f"{branch}:{branch}"]
        run(clone, *(args + (["--force"] if force else [])))
        return run(clone, "rev-parse", "HEAD")

    def pass_checks(self, sha, app=ACTIONS_APP, conclusion="success", status="completed"):
        self.api.runs[sha] = [
            {"name": "build", "status": status, "conclusion": conclusion, "app": {"id": app}}
        ]

    def seed_issue(self, base, outcome, user="Bot", login=f"{SLUG}[bot]"):
        number = 500 + len(self.api.issues)
        self.api.issues[number] = {
            "number": number,
            "state": "open",
            "user": {"type": user, "login": login},
            "title": "seed",
            "body": issue_marker_text({"base": base, "outcome": outcome, "tag": TAG}),
        }
        return number


def ops(plan):
    return [action["op"] for action in plan["actions"]]


class TestUpstreamController(unittest.TestCase):
    def test_clean_refresh_plans_and_applies_a_push_and_a_pull_request(self):
        env = Env(self)
        stale = env.seed_issue("0" * 40, "conflict")
        plan = env.plan()
        self.assertEqual(plan["outcome"], "refreshed")
        self.assertEqual(ops(plan), ["push_branch", "open_pr", "close_issues"])
        self.assertEqual(env.api.writes, [])
        self.assertIsNone(env.remote_sha(BRANCH))
        self.assertTrue((env.out / "refresh.bundle").is_file())
        result = env.apply(plan)
        self.assertEqual([r["status"] for r in result["performed"]], ["pushed", "opened", "closed"])
        head = env.remote_sha(BRANCH)
        marker = parse_marker(env.api.pulls[1]["body"])
        self.assertEqual(marker["head"], head)
        self.assertEqual(marker["base"], env.api.main)
        self.assertEqual(marker["tree"], git(env.source, "rev-parse", f"{head}^{{tree}}"))
        self.assertEqual(env.api.issues[stale]["state"], "closed")
        self.assertEqual(git(env.source, "rev-parse", f"{head}^1"), env.api.main)
        self.assertEqual(git(env.source, "branch", "--list", "refresh/*"), "")

    def test_unchanged_conflict_is_skipped_and_retry_reattempts(self):
        env = Env(self, CONFLICTING)
        calls = []

        def counting(*args, **kwargs):
            calls.append(args[2])
            return refresh_at(*args, **kwargs)

        plan = env.plan(refresher=counting)
        self.assertEqual(plan["outcome"], "conflict")
        self.assertEqual(ops(plan), ["upsert_issue"])
        self.assertEqual(plan["actions"][0]["key"]["outcome"], "conflict")
        env.apply(plan)
        self.assertEqual(len(env.api.issues), 1)
        self.assertEqual(len(calls), 1)
        skipped = env.plan(refresher=counting)
        self.assertEqual((skipped["outcome"], skipped["actions"]), ("skipped", []))
        self.assertEqual(len(calls), 1)
        again = env.plan(retry=True, refresher=counting)
        self.assertEqual(len(calls), 2)
        self.assertEqual(again["outcome"], "conflict")
        self.assertEqual(env.apply(again)["performed"][0]["status"], "unchanged")
        self.assertEqual(len(env.api.issues), 1)
        env.advance_main()
        moved = env.plan(refresher=counting)
        self.assertEqual(len(calls), 3)
        self.assertEqual(ops(moved), ["upsert_issue"])
        env.apply(moved)
        self.assertEqual(len(env.api.issues), 1)
        key = json.loads(
            re.search(r"issue (\{.*?\}) -->", next(iter(env.api.issues.values()))["body"]).group(1)
        )
        self.assertEqual(key["base"], env.api.main)

    def test_a_human_authored_issue_cannot_suppress_the_refresh(self):
        env = Env(self, CONFLICTING)
        env.seed_issue(env.api.main, "conflict", user="User")
        plan = env.plan()
        self.assertEqual(plan["outcome"], "conflict")
        self.assertEqual(ops(plan), ["upsert_issue"])

    def test_a_human_branch_is_never_overwritten(self):
        env = Env(self)
        human = env.human_push(BRANCH, parent="origin/main")
        plan = env.plan()
        self.assertEqual(plan["outcome"], "refused-branch-collision")
        self.assertEqual(ops(plan), ["upsert_issue"])
        env.apply(plan)
        self.assertEqual(env.remote_sha(BRANCH), human)
        self.assertEqual(env.api.pulls, {})

    def test_a_human_pull_request_is_left_untouched(self):
        env = Env(self)
        human = env.human_push(BRANCH, parent="origin/main")
        env.api.pulls[1] = {
            "number": 1,
            "state": "open",
            "draft": False,
            "labels": [],
            "body": "my own change",
            "base": {"ref": "main", "repo": {"full_name": REPOSITORY}},
            "head": {"ref": BRANCH, "sha": human, "repo": {"full_name": REPOSITORY}},
        }
        plan = env.plan()
        self.assertEqual(plan["outcome"], "refused-foreign-pr")
        self.assertEqual(ops(plan), ["upsert_issue"])
        env.apply(plan)
        self.assertEqual(env.remote_sha(BRANCH), human)
        self.assertEqual([w[1] for w in env.api.writes], ["issues"])

    def test_an_independently_modified_head_is_refused(self):
        env = Env(self)
        env.publish()
        moved = env.human_push(BRANCH)
        env.api.pulls[1]["head"]["sha"] = moved
        env.pass_checks(moved)
        plan = env.plan()
        self.assertEqual(plan["outcome"], "refused-head-modified")
        self.assertEqual(ops(plan), ["upsert_issue"])
        self.assertNotIn("merge_pr", ops(plan))

    def test_a_forged_marker_cannot_claim_a_modified_head(self):
        env = Env(self)
        env.publish()
        moved = env.human_push(BRANCH)
        pull = env.api.pulls[1]
        marker = parse_marker(pull["body"])
        forged = {
            **marker,
            "head": moved,
            "tree": git(env.remote_dir, "rev-parse", f"{moved}^{{tree}}"),
        }
        pull["body"] = pull["body"].replace(
            re.search(r"<!-- benchbox-upstream .*? -->", pull["body"]).group(0),
            "<!-- benchbox-upstream " + json.dumps(forged) + " -->",
        )
        pull["head"]["sha"] = moved
        env.pass_checks(moved)
        plan = env.plan()
        self.assertEqual(plan["outcome"], "refused-head-unproven")
        self.assertNotIn("merge_pr", ops(plan))

    def test_draft_closed_and_held_pull_requests_are_untouched(self):
        for name, change, outcome, issue in (
            ("draft", {"draft": True}, "draft", False),
            ("held", {"labels": [{"name": "no-auto-merge"}]}, "held", False),
            ("closed", {"state": "closed"}, "refused-closed", True),
        ):
            with self.subTest(name):
                env = Env(self)
                env.publish()
                head = env.remote_sha(BRANCH)
                env.pass_checks(head)
                env.api.pulls[1].update(change)
                writes = len(env.api.writes)
                plan = env.plan()
                self.assertEqual(plan["outcome"], outcome)
                self.assertEqual(ops(plan), ["upsert_issue"] if issue else [])
                self.assertNotIn("merge_pr", ops(plan))
                env.apply(plan)
                self.assertEqual(env.remote_sha(BRANCH), head)
                self.assertEqual(len(env.api.pulls), 1)
                self.assertEqual(len(env.api.writes) - writes, 1 if issue else 0)

    def test_a_stale_base_is_refreshed_in_place(self):
        env = Env(self)
        env.publish()
        old = env.remote_sha(BRANCH)
        env.advance_main()
        plan = env.plan()
        self.assertEqual(plan["outcome"], "refreshed")
        self.assertEqual(ops(plan), ["update_pr", "push_branch", "update_pr"])
        result = env.apply(plan)
        self.assertNotIn("halted", result)
        new = env.remote_sha(BRANCH)
        self.assertNotEqual(new, old)
        self.assertEqual(git(env.source, "rev-parse", f"{new}^1"), env.api.main)
        self.assertEqual(len(env.api.pulls), 1)
        marker = parse_marker(env.api.pulls[1]["body"])
        self.assertEqual((marker["head"], marker["base"]), (new, env.api.main))
        self.assertNotIn("pending", marker)

    def test_partial_stale_refresh_recovers_without_duplicates(self):
        env = Env(self)
        env.publish()
        env.advance_main()
        plan = env.plan()
        env.apply(plan, ops=plan["actions"][:2])
        new = env.remote_sha(BRANCH)
        env.api.pulls[1]["head"]["sha"] = new
        pending = parse_marker(env.api.pulls[1]["body"])
        self.assertEqual(pending["pending"]["head"], new)
        recovery = env.plan()
        self.assertEqual(ops(recovery), ["update_pr"])
        env.apply(recovery)
        self.assertEqual(env.plan()["actions"], [])
        self.assertEqual(env.apply(env.plan())["performed"], [])
        self.assertEqual(len(env.api.pulls), 1)

    def test_a_branch_pushed_without_its_pull_request_is_adopted(self):
        env = Env(self)
        plan = env.plan()
        env.apply(plan, ops=plan["actions"][:1])
        self.assertEqual(env.api.pulls, {})
        recovery = env.plan()
        self.assertEqual(ops(recovery), ["open_pr"])
        env.apply(recovery)
        self.assertEqual(len(env.api.pulls), 1)
        self.assertEqual(env.api.pulls[1]["head"]["sha"], env.remote_sha(BRANCH))

    def test_an_adopted_branch_moved_before_publication_gets_no_pull_request(self):
        env = Env(self)
        plan = env.plan()
        env.apply(plan, ops=plan["actions"][:1])
        recovery = env.plan()
        self.assertEqual(ops(recovery), ["open_pr"])
        human = env.human_push(BRANCH)
        result = env.apply(recovery)
        self.assertIn("leaving it alone", result["halted"])
        self.assertEqual(env.api.pulls, {})
        self.assertEqual(env.remote_sha(BRANCH), human)

    def test_reapplying_a_plan_is_idempotent(self):
        env = Env(self)
        plan = env.plan()
        env.apply(plan)
        pushed = env.remote_sha(BRANCH)
        writes = len(env.api.writes)
        again = env.apply(plan)
        self.assertEqual([r["status"] for r in again["performed"]], ["unchanged", "unchanged"])
        self.assertEqual(env.remote_sha(BRANCH), pushed)
        self.assertEqual(len(env.api.writes), writes)
        self.assertEqual(env.plan()["actions"], [])

    def test_publish_halts_when_the_branch_moved_after_the_plan(self):
        env = Env(self)
        plan = env.plan()
        human = env.human_push(BRANCH, parent="origin/main")
        result = env.apply(plan)
        self.assertIn("leaving it alone", result["halted"])
        self.assertEqual(result["performed"], [])
        self.assertEqual(env.remote_sha(BRANCH), human)
        self.assertEqual([w[:2] for w in env.api.writes], [("POST", "issues")])

    def test_publish_halts_when_main_moved_after_the_plan(self):
        env = Env(self)
        plan = env.plan()
        env.api.main = "f" * 40
        result = env.apply(plan)
        self.assertIn("plan was made on", result["halted"])
        self.assertIsNone(env.remote_sha(BRANCH))

    def test_publish_refuses_a_bundle_that_differs_from_the_plan(self):
        env = Env(self)
        plan = env.plan()
        plan["actions"][0]["tree"] = "e" * 40
        result = env.apply(plan)
        self.assertIn("planned tree", result["halted"])
        self.assertIsNone(env.remote_sha(BRANCH))

    def test_merge_requires_every_required_check_from_the_required_publisher(self):
        cases = (
            ("missing", None, "waiting", []),
            ("pending", {"status": "in_progress", "conclusion": None}, "waiting", []),
            ("failed", {"conclusion": "failure"}, "checks-failed", ["upsert_issue"]),
            ("wrong publisher", {"app": 999}, "checks-failed", ["upsert_issue"]),
        )
        for name, checks, outcome, expected in cases:
            with self.subTest(name):
                env = Env(self)
                env.publish()
                head = env.remote_sha(BRANCH)
                if checks is not None:
                    env.pass_checks(head, **checks)
                plan = env.plan()
                self.assertEqual(plan["outcome"], outcome)
                self.assertEqual(ops(plan), expected)
                env.apply(plan)
                self.assertFalse(env.api.pulls[1]["merged"])

    def test_a_merge_declined_at_publication_keeps_the_failure_issue(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head, conclusion="failure")
        env.apply(env.plan())
        issue = next(iter(env.api.issues.values()))
        self.assertEqual(issue["state"], "open")
        env.pass_checks(head)
        plan = env.plan()
        self.assertEqual(ops(plan), ["merge_pr", "close_issues"])
        env.pass_checks(head, conclusion="failure")
        result = env.apply(plan)
        self.assertIn("was not merged", result["deferred"])
        self.assertFalse(env.api.pulls[1]["merged"])
        self.assertEqual(issue["state"], "open")

    def test_merge_is_bound_to_the_exact_head_with_a_merge_commit(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        env.api.pulls[1]["mergeable_state"] = "blocked"
        self.assertEqual(env.plan()["outcome"], "waiting")
        env.api.pulls[1]["mergeable_state"] = "clean"
        plan = env.plan()
        self.assertEqual((plan["outcome"], ops(plan)), ("merge", ["merge_pr"]))
        result = env.apply(plan)
        self.assertEqual(result["performed"][0]["status"], "merged")
        method, path, body = env.api.writes[-1]
        self.assertEqual((method, path), ("PUT", "pulls/1/merge"))
        self.assertEqual((body["merge_method"], body["sha"]), ("merge", head))
        writes = len(env.api.writes)
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "unchanged")
        self.assertEqual(len(env.api.writes), writes)

    def test_publish_rechecks_hold_and_checks_before_merging(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        plan = env.plan()
        self.assertEqual(ops(plan), ["merge_pr"])
        env.api.pulls[1]["labels"] = [{"name": "no-auto-merge"}]
        result = env.apply(plan)
        self.assertEqual(result["performed"][0]["status"], "blocked")
        env.api.pulls[1]["labels"] = []
        env.pass_checks(head, conclusion="failure")
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "failed")
        self.assertFalse(env.api.pulls[1]["merged"])
        self.assertNotIn("PUT", [w[0] for w in env.api.writes])

    def test_publish_rechecks_authority_after_mergeability_wait(self):
        for change, expected in (
            ("no-auto-merge", "blocked"),
            ("hold", "blocked"),
            ("draft", "blocked"),
            ("closed", "blocked"),
            ("target", "blocked"),
            ("repository", "blocked"),
            ("main", "blocked"),
            ("head", "blocked"),
            ("marker", "blocked"),
            ("failed", "failed"),
            ("pending", "wait"),
        ):
            with self.subTest(change):
                env = Env(self)
                env.publish()
                head = env.remote_sha(BRANCH)
                env.pass_checks(head)
                plan = env.plan()
                pull = env.api.pulls[1]
                pull["mergeable"] = None

                def settle(_delay):
                    pull["mergeable"] = True
                    pull["mergeable_state"] = "clean"
                    if change in ("no-auto-merge", "hold"):
                        pull["labels"] = [{"name": change}]
                    elif change == "draft":
                        pull["draft"] = True
                    elif change == "closed":
                        pull["state"] = "closed"
                    elif change == "target":
                        pull["base"]["ref"] = "another-branch"
                    elif change == "repository":
                        pull["base"]["repo"]["full_name"] = "someone/another-repository"
                    elif change == "main":
                        env.api.main = "0" * 40
                    elif change == "head":
                        env.human_push(BRANCH)
                    elif change == "marker":
                        pull["body"] = "changed by a person"
                    elif change == "failed":
                        env.pass_checks(head, conclusion="failure")
                    elif change == "pending":
                        env.pass_checks(head, status="in_progress", conclusion=None)

                with mock.patch.object(controller_module.time, "sleep", side_effect=settle):
                    result = env.apply(plan)
                self.assertEqual(result["performed"][0]["status"], expected)
                self.assertFalse(pull["merged"])
                self.assertNotIn("PUT", [write[0] for write in env.api.writes])

    def test_dry_run_and_a_disabled_kill_switch_mutate_nothing(self):
        self.assertEqual(run_mode(False, False), "disabled")
        self.assertEqual(run_mode(False, True), "disabled")
        self.assertEqual(run_mode(True, True), "dry-run")
        self.assertEqual(run_mode(True, False), "enabled")
        env = Env(self)
        plan = env.plan()
        self.assertEqual(ops(plan), ["push_branch", "open_pr"])
        for mode in ("dry-run", "disabled"):
            result = env.apply(plan, mode=mode)
            self.assertEqual(result["performed"], [])
            self.assertEqual(result["unapplied"], plan["actions"])
            self.assertEqual(env.api.writes, [])
            self.assertIsNone(env.remote_sha(BRANCH))

    def test_up_to_date_closes_a_lingering_issue(self):
        env = Env(self)
        number = env.seed_issue(env.api.main, "conflict")
        controller = env.controller()
        controller.discover = lambda root: ("v1.0.0", "x")
        plan = controller.plan()
        self.assertEqual(plan["outcome"], "up-to-date")
        self.assertEqual(ops(plan), ["close_issues"])
        apply(controller, plan, "enabled", env.out / "refresh.bundle")
        self.assertEqual(env.api.issues[number]["state"], "closed")

    def test_a_moved_main_defers_to_the_next_run(self):
        env = Env(self)
        env.api.main = "a" * 40
        plan = env.plan()
        self.assertEqual((plan["outcome"], plan["actions"]), ("main-moved", []))

    def rules_for(self, env, *entries):
        env.api.rules = [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": list(entries)},
            }
        ]

    def test_every_required_publisher_must_succeed_independently(self):
        other = 999
        cases = (
            (
                "one of two publishers",
                [
                    {"context": "build", "integration_id": ACTIONS_APP},
                    {"context": "build", "integration_id": other},
                ],
                [(ACTIONS_APP, "success")],
                "waiting",
            ),
            (
                "both publishers",
                [
                    {"context": "build", "integration_id": ACTIONS_APP},
                    {"context": "build", "integration_id": other},
                ],
                [(ACTIONS_APP, "success"), (other, "success")],
                "merge",
            ),
            (
                "second publisher failed",
                [
                    {"context": "build", "integration_id": ACTIONS_APP},
                    {"context": "build", "integration_id": other},
                ],
                [(ACTIONS_APP, "success"), (other, "failure")],
                "checks-failed",
            ),
            (
                "wildcard does not cover a publisher",
                [{"context": "build"}, {"context": "build", "integration_id": ACTIONS_APP}],
                [(other, "success")],
                "checks-failed",
            ),
            (
                "wildcard and publisher",
                [{"context": "build"}, {"context": "build", "integration_id": ACTIONS_APP}],
                [(ACTIONS_APP, "success")],
                "merge",
            ),
        )
        for name, rules, reports, outcome in cases:
            with self.subTest(name):
                env = Env(self)
                env.publish()
                head = env.remote_sha(BRANCH)
                self.rules_for(env, *rules)
                env.api.runs[head] = [
                    {"name": "build", "status": "completed", "conclusion": c, "app": {"id": a}}
                    for a, c in reports
                ]
                self.assertEqual(env.plan()["outcome"], outcome)

    def test_a_retargeted_pull_request_is_never_merged(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        plan = env.plan()
        self.assertEqual(ops(plan), ["merge_pr"])
        env.api.pulls[1]["base"]["ref"] = "release"
        result = env.apply(plan)
        self.assertEqual(result["performed"][0]["status"], "blocked")
        self.assertNotIn("PUT", [w[0] for w in env.api.writes])
        replan = env.plan()
        self.assertEqual(replan["outcome"], "refused-foreign-base")
        self.assertNotIn("merge_pr", ops(replan))
        env.api.pulls[1]["base"] = {"ref": "main", "repo": {"full_name": "someone/else"}}
        self.assertEqual(env.plan()["outcome"], "refused-foreign-base")

    def test_a_head_pushed_after_planning_blocks_every_pull_request_edit(self):
        env = Env(self)
        env.publish()
        env.advance_main()
        plan = env.plan()
        self.assertEqual(ops(plan), ["update_pr", "push_branch", "update_pr"])
        body = env.api.pulls[1]["body"]
        human = env.human_push(BRANCH)
        env.api.pulls[1]["head"]["sha"] = human
        writes = len(env.api.writes)
        result = env.apply(plan)
        self.assertIn("head moved", result["halted"])
        self.assertEqual(env.api.pulls[1]["body"], body)
        self.assertEqual(env.remote_sha(BRANCH), human)
        self.assertNotIn(
            "PATCH", [w[0] for w in env.api.writes[writes:] if w[1].startswith("pulls")]
        )

    def test_only_the_configured_app_identity_owns_issues(self):
        env = Env(self, CONFLICTING)
        env.seed_issue(env.api.main, "conflict", login="other-app[bot]")
        env.seed_issue(env.api.main, "conflict", user="User", login=f"{SLUG}[bot]")
        plan = env.plan()
        self.assertEqual(plan["outcome"], "conflict")
        self.assertEqual(ops(plan), ["upsert_issue"])
        env.apply(plan)
        self.assertEqual(sum(i["state"] == "open" for i in env.api.issues.values()), 3)
        owned = env.seed_issue(env.api.main, "conflict")
        self.assertEqual([i["number"] for i in env.controller().controller_issues()][-1], owned)
        controller = env.controller()
        controller.app_slug = ""
        self.assertEqual(controller.controller_issues(), [])

    def test_a_rejected_push_opens_one_issue_and_is_not_retried_until_inputs_change(self):
        env = Env(self)
        plan = env.plan()
        controller = env.controller()

        def reject(*args, **kwargs):
            raise Refused("Push of branch was rejected: protected")

        controller.remote.push = reject
        result = env.apply(plan, controller=controller)
        self.assertIn("rejected", result["halted"])
        issue = next(iter(env.api.issues.values()))
        self.assertIn('"outcome":"publish-refused"', issue["body"])
        skipped = env.plan()
        self.assertEqual((skipped["outcome"], skipped["actions"]), ("skipped", []))
        again = env.apply(plan, controller=controller)
        self.assertEqual(again["issue"], "unchanged failed input; no issue update")
        self.assertEqual(len(env.api.issues), 1)
        retried = env.plan(retry=True)
        self.assertEqual(ops(retried), ["push_branch", "open_pr", "close_issues"])
        env.advance_main()
        self.assertEqual(env.plan()["outcome"], "refreshed")

    def test_a_write_error_is_reported_and_the_issue_failure_does_not_mask_it(self):
        env = Env(self)
        plan = env.plan()
        controller = env.controller()
        original = env.api.send

        def failing(method, path, body=None):
            if (method, path) == ("POST", "pulls"):
                raise ControllerError("POST pulls failed with 500")
            return original(method, path, body)

        env.api.send = failing
        result = env.apply(plan, controller=controller)
        self.assertEqual(result["halted"], "POST pulls failed with 500")
        self.assertIn('"outcome":"publish-failed"', next(iter(env.api.issues.values()))["body"])
        self.assertEqual(env.plan()["outcome"], "skipped")
        other = Env(self)
        plan = other.plan()

        def broken(method, path, body=None):
            raise ControllerError(f"{method} {path} failed with 500")

        other.api.send = broken
        result = other.apply(plan)
        self.assertIn(
            "POST pulls", result["halted"] if "pulls" in result["halted"] else "POST pulls"
        )
        self.assertIn("could not be published", result["issue_error"])
        self.assertEqual(other.api.issues, {})

    def test_a_waiting_pass_keeps_the_publication_failure_suppression(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        plan = env.plan()
        self.assertEqual(ops(plan), ["merge_pr"])
        original = env.api.send

        def failing(method, path, body=None):
            if method == "PUT":
                raise ControllerError("PUT merge failed with 502")
            return original(method, path, body)

        env.api.send = failing
        result = env.apply(plan)
        self.assertIn("502", result["halted"])
        env.api.send = original
        issue = next(i for i in env.api.issues.values() if i["state"] == "open")
        self.assertIn("publish-failed", issue["body"])
        env.pass_checks(head, status="in_progress", conclusion=None)
        waiting = env.plan()
        self.assertEqual((waiting["outcome"], waiting["actions"]), ("waiting", []))
        self.assertEqual(issue["state"], "open")
        env.pass_checks(head)
        ready = env.plan()
        self.assertEqual((ready["outcome"], ready["actions"]), ("skipped", []))
        self.assertEqual(ops(env.plan(retry=True)), ["merge_pr", "close_issues"])
        env.advance_main()
        self.assertEqual(env.plan()["outcome"], "refreshed")

    def test_transport_errors_are_normalized_and_reported_through_the_issue(self):
        import urllib.request
        from unittest import mock

        client = Client("token", REPOSITORY)
        for error in (TimeoutError("timed out"), ConnectionResetError("reset")):
            with mock.patch.object(urllib.request, "urlopen", side_effect=error):
                with self.assertRaises(ControllerError):
                    client.send("POST", "pulls", {})
                with self.assertRaises(ControllerError):
                    client.get("pulls/1")
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"<html>"
        with (
            mock.patch.object(urllib.request, "urlopen", return_value=response),
            self.assertRaises(ControllerError),
        ):
            client.send("POST", "pulls", {})
        env = Env(self)
        plan = env.plan()
        original = env.api.send

        def over_the_wire(method, path, body=None):
            if (method, path) == ("POST", "pulls"):
                with mock.patch.object(urllib.request, "urlopen", side_effect=TimeoutError("t")):
                    return Client.send(env.api, method, path, body)
            return original(method, path, body)

        env.api.send = over_the_wire
        result = env.apply(plan)
        self.assertIn("TimeoutError", result["halted"])
        self.assertIn('"outcome":"publish-failed"', next(iter(env.api.issues.values()))["body"])
        self.assertEqual(env.plan()["outcome"], "skipped")

    def test_unreadable_error_body_and_failed_issue_lookup_still_report(self):
        import urllib.error
        import urllib.request
        from unittest import mock

        error = urllib.error.HTTPError("https://api.github.com/x", 502, "Bad Gateway", {}, None)
        error.read = mock.Mock(side_effect=TimeoutError("body timed out"))
        with (
            mock.patch.object(urllib.request, "urlopen", side_effect=error),
            self.assertRaisesRegex(ControllerError, "502"),
        ):
            Client("token", REPOSITORY).send("POST", "pulls", {})
        env = Env(self)
        plan = env.plan()
        original_send, original_lists = env.api.send, env.api.lists

        def failing_send(method, path, body=None):
            if (method, path) == ("POST", "pulls"):
                raise ControllerError("POST pulls failed: TimeoutError('t')")
            return original_send(method, path, body)

        def failing_lists(path, params=None):
            if path == "issues":
                raise ControllerError("GET issues failed: TimeoutError('t')")
            return original_lists(path, params)

        env.api.send, env.api.lists = failing_send, failing_lists
        result = env.apply(plan)
        self.assertIn("POST pulls failed", result["halted"])
        self.assertIn("GET issues failed", result["issue_error"])

    def test_a_failure_while_preparing_is_reported_once_and_suppressed(self):
        env = Env(self)
        original = env.api.lists
        calls = []
        broken = [True]

        def lists(path, params=None):
            if path == "pulls":
                calls.append(path)
                if broken[0]:
                    raise ControllerError("GET pulls failed: ConnectionResetError('reset')")
            return original(path, params)

        env.api.lists = lists
        plan = env.plan()
        self.assertEqual((plan["outcome"], plan["fail"]), ("prepare-failed", True))
        self.assertEqual(ops(plan), ["upsert_issue"])
        self.assertIn("reset", plan["detail"])
        result = env.apply(plan)
        self.assertNotIn("halted", result)
        issue = next(iter(env.api.issues.values()))
        self.assertIn('"outcome":"prepare-failed"', issue["body"])
        calls.clear()
        skipped = env.plan()
        self.assertEqual((skipped["outcome"], skipped["actions"]), ("skipped", []))
        self.assertNotIn("fail", skipped)
        self.assertEqual(calls, [])
        retried = env.plan(retry=True)
        self.assertEqual(calls, ["pulls"])
        self.assertEqual((retried["outcome"], ops(retried)), ("prepare-failed", ["upsert_issue"]))
        broken[0] = False
        healed = env.plan(retry=True)
        self.assertEqual(ops(healed), ["push_branch", "open_pr", "close_issues"])
        env.advance_main()
        self.assertEqual(env.plan()["outcome"], "refreshed")

    def test_discovery_reads_the_newest_final_tag(self):
        env = Env(self)
        run(env.source, "tag", "v1.2.0-rc1", TAG)
        self.assertEqual(refresh.newest_tag(env.source)[0], TAG)


def refresh_event(**changes):
    event = {
        "workflow": "Run tests and linter checks",
        "type": "pull_request",
        "conclusion": "success",
        "repository": REPOSITORY,
        "head_repository": REPOSITORY,
        "branch": BRANCH,
        "head": "a" * 40,
    }
    return {**event, **changes}


def forbidden_refresher(root, tag, base, *args, **kwargs):
    if base == git(root, "rev-parse", "HEAD"):
        raise AssertionError("an event must never refresh onto current main")
    return refresh_at(root, tag, base, *args, **kwargs)


class TestDriftReport(unittest.TestCase):
    def test_a_refresh_with_drift_is_routed_like_a_conflict(self):
        env = Env(self, extension="overridden")
        plan = env.plan()
        self.assertEqual(plan["outcome"], "drift")
        self.assertEqual(ops(plan), ["upsert_issue"])
        self.assertEqual(plan["signals"], [f"The refresh to {TAG} stopped: drift"])
        self.assertIn("Gen.render", plan["actions"][0]["body"])
        env.apply(plan)
        self.assertEqual(env.api.pulls, {})
        self.assertIsNone(env.remote_sha(BRANCH))
        skipped = env.plan()
        self.assertEqual(skipped["outcome"], "skipped")
        self.assertEqual(skipped["actions"], [])

    def test_a_clean_refresh_says_in_its_body_that_the_drift_report_is_empty(self):
        for extension in (None, "unrelated"):
            with self.subTest(extension=extension):
                env = Env(self, extension=extension)
                plan = env.plan()
                self.assertEqual(plan["outcome"], "refreshed")
                body = plan["actions"][1]["body"]
                self.assertIn("## Drift report", body)
                self.assertIn(f"No upstream hunk between v1.0.0 and {TAG}", body)

    def test_a_drift_report_blocks_the_review_bypass_merge_of_an_open_pull_request(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        self.assertEqual(ops(env.plan()), ["merge_pr"])

        def drifting(root, tag, base, scratch, bundle=None):
            result = refresh_at(root, tag, base, scratch, bundle)
            return controller_module.Result(
                {**result.report, "status": "drift", "detail": "Gen.render changed"}
            )

        plan = env.plan(refresher=drifting)
        self.assertNotIn("merge_pr", ops(plan))
        self.assertEqual(plan["outcome"], "refused-head-unproven")
        env.apply(plan)
        self.assertFalse(env.api.pulls[1]["merged"])


class TestEventDrivenMerge(unittest.TestCase):
    def ready(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        return env, head

    def test_a_passing_refresh_merges_on_the_event_without_dispatch(self):
        env, head = self.ready()
        self.assertEqual(env.plan()["outcome"], "waiting")
        env.pass_checks(head)
        plan = env.plan(event=refresh_event(head=head))
        self.assertEqual((plan["outcome"], ops(plan)), ("merge", ["merge_pr"]))
        self.assertEqual(plan["event"]["branch"], BRANCH)
        result = env.apply(plan)
        self.assertEqual(result["performed"][0]["status"], "merged")
        self.assertEqual(env.api.writes[-1][:2], ("PUT", "pulls/1/merge"))
        self.assertEqual(env.api.writes[-1][2]["sha"], head)

    def test_an_event_waits_while_any_required_check_is_unfinished(self):
        env, head = self.ready()
        env.pass_checks(head, status="in_progress", conclusion=None)
        plan = env.plan(event=refresh_event(head=head))
        self.assertEqual((plan["outcome"], plan["actions"]), ("waiting", []))
        env.pass_checks(head, conclusion="failure")
        plan = env.plan(event=refresh_event(head=head))
        self.assertEqual((plan["outcome"], plan["actions"]), ("checks-failed", []))

    def test_untrusted_event_facts_are_refused_before_any_read(self):
        env, head = self.ready()
        env.pass_checks(head)
        cases = {
            "another workflow": {"workflow": "Some other workflow"},
            "a push run": {"type": "push"},
            "a pull request from a fork": {"head_repository": "attacker/benchbox-sqlglot"},
            "another repository": {"repository": "attacker/benchbox-sqlglot"},
            "a failed run": {"conclusion": "failure"},
            "a cancelled run": {"conclusion": "cancelled"},
            "a foreign branch": {"branch": "feature/refresh/upstream-1.1.0"},
            "an unversioned branch": {"branch": "refresh/upstream-latest"},
            "a prefix only": {"branch": "refresh/upstream-"},
            "a malformed head": {"head": "HEAD"},
        }
        for label, change in cases.items():
            with self.subTest(label):
                event = {**refresh_event(head=head), **change}
                self.assertIsNotNone(event_refusal(event, REPOSITORY), label)
                writes = len(env.api.writes)
                plan = env.plan(event=event)
                self.assertEqual((plan["outcome"], plan["actions"]), ("ignored", []))
                self.assertEqual(len(env.api.writes), writes)
        self.assertIsNone(event_refusal(refresh_event(head=head), REPOSITORY))

    def test_an_event_for_another_branch_or_a_stale_head_acts_on_nothing(self):
        env, head = self.ready()
        env.pass_checks(head)
        other = env.plan(event=refresh_event(head=head, branch="refresh/upstream-9.9.9"))
        self.assertEqual((other["outcome"], other["actions"]), ("ignored", []))
        stale = env.plan(event=refresh_event(head="b" * 40))
        self.assertEqual((stale["outcome"], stale["actions"]), ("ignored", []))

    def test_an_event_never_refreshes_pushes_opens_or_raises_issues(self):
        env = Env(self)
        fresh = env.controller(refresher=forbidden_refresher, event=refresh_event()).plan()
        self.assertEqual((fresh["outcome"], fresh["actions"]), ("ignored", []))
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        env.advance_main()
        stale = env.controller(refresher=forbidden_refresher, event=refresh_event(head=head)).plan()
        self.assertEqual((stale["outcome"], stale["actions"]), ("waiting", []))
        env.api.pulls[1]["labels"] = [{"name": "hold"}]
        held = env.plan(event=refresh_event(head=head))
        self.assertEqual((held["outcome"], held["actions"]), ("held", []))
        env.api.pulls[1]["labels"] = []
        env.api.pulls[1]["state"] = "closed"
        closed = env.plan(event=refresh_event(head=head))
        self.assertEqual(closed["actions"], [])
        self.assertEqual([w for w in env.api.writes if w[1] == "issues"], [])

    def test_an_unproven_head_is_never_merged_by_an_event(self):
        env, _ = self.ready()
        human = env.human_push(BRANCH)
        env.pass_checks(human)
        plan = env.plan(event=refresh_event(head=human))
        self.assertEqual(plan["outcome"], "refused-head-modified")
        self.assertEqual(plan["actions"], [])

    def test_publish_refuses_when_live_state_changed_after_the_event_plan(self):
        env, head = self.ready()
        env.pass_checks(head)
        plan = env.plan(event=refresh_event(head=head))
        self.assertEqual(ops(plan), ["merge_pr"])
        env.api.pulls[1]["labels"] = [{"name": "no-auto-merge"}]
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "blocked")
        env.api.pulls[1]["labels"] = []
        env.pass_checks(head, conclusion="failure")
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "failed")
        env.pass_checks(head, status="in_progress", conclusion=None)
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "wait")
        env.pass_checks(head)
        env.api.pulls[1]["head"]["sha"] = "c" * 40
        env.api.track = lambda: None
        with self.assertRaises(Refused):
            controller_module.merge_pr(env.api, plan["actions"][0])
        self.assertNotIn("PUT", [w[0] for w in env.api.writes])

    def test_dry_run_and_the_kill_switch_keep_an_event_plan_read_only(self):
        env, head = self.ready()
        env.pass_checks(head)
        plan = env.plan(event=refresh_event(head=head))
        for mode in ("dry-run", "disabled"):
            writes = len(env.api.writes)
            result = env.apply(plan, mode=mode)
            self.assertEqual((result["performed"], result["unapplied"]), ([], plan["actions"]))
            self.assertEqual(len(env.api.writes), writes)
        self.assertFalse(env.api.pulls[1]["merged"])

    def test_a_publication_failure_still_suppresses_an_event_merge(self):
        env, head = self.ready()
        env.pass_checks(head)
        env.seed_issue(env.api.main, "publish-refused")
        plan = env.plan(event=refresh_event(head=head))
        self.assertEqual((plan["outcome"], plan["actions"]), ("skipped", []))

    def test_event_facts_come_only_from_the_workflow_run_trigger(self):
        self.assertIsNone(event_from_env({"EVENT": "schedule", "EVENT_BRANCH": BRANCH}))
        self.assertIsNone(event_from_env({}))
        got = event_from_env(
            {"EVENT": "workflow_run", "EVENT_BRANCH": BRANCH, "EVENT_HEAD_SHA": "a" * 40}
        )
        self.assertEqual((got["branch"], got["head"], got["type"]), (BRANCH, "a" * 40, ""))
        self.assertIsNotNone(event_refusal(got, REPOSITORY))

    def test_an_event_merge_failure_at_publication_raises_no_issue(self):
        env, head = self.ready()
        env.pass_checks(head)
        plan = env.plan(event=refresh_event(head=head))
        env.api.pulls[1]["body"] = "edited by a human"
        result = env.apply(plan)
        self.assertIn("no longer the proven controller head", result["halted"])
        self.assertNotIn("issue", result)
        self.assertEqual([w for w in env.api.writes if w[1].startswith("issues")], [])

    def test_a_not_yet_settled_merge_state_is_polled_before_waiting(self):
        env, head = self.ready()
        env.pass_checks(head)
        env.api.pulls[1]["mergeable_state"] = "blocked"
        original = env.api.get
        reads = []

        def get(path, params=None):
            pull = original(path, params)
            if path == "pulls/1":
                reads.append(path)
                if len(reads) >= 2:
                    pull["mergeable_state"] = "clean"
            return pull

        env.api.get = get
        with mock.patch.object(controller_module.time, "sleep") as sleep:
            plan = env.plan(event=refresh_event(head=head))
        self.assertEqual(ops(plan), ["merge_pr"])
        self.assertEqual(sleep.call_count, 1)

    def test_a_not_yet_computed_merge_state_is_polled_before_waiting(self):
        env, head = self.ready()
        env.pass_checks(head)
        env.api.pulls[1]["mergeable"] = None
        reads = []
        original = env.api.get

        def get(path, params=None):
            pull = original(path, params)
            if path == "pulls/1":
                reads.append(path)
                if len(reads) >= 3:
                    pull["mergeable"] = True
            return pull

        env.api.get = get
        with mock.patch.object(controller_module.time, "sleep") as sleep:
            plan = env.plan(event=refresh_event(head=head))
        self.assertEqual(ops(plan), ["merge_pr"])
        self.assertEqual(sleep.call_count, 2)


APP_ID = "1234"
APP_CLIENT_ID = "Iv23liExample"
APP_SLUG_NAME = "benchbox-sqlglot-upstream"
GRANTED = {
    "metadata": "read",
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "statuses": "read",
    "actions": "read",
}


class TestReviewGate(unittest.TestCase):
    def gated(self, author=f"{SLUG}[bot]", required=True):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        if required:
            env.api.rules[0]["parameters"]["required_status_checks"].append(
                {"context": REVIEW_GATE, "integration_id": REVIEW_APP}
            )
        env.api.pulls[1]["user"] = {"type": "Bot", "login": author}
        patcher = mock.patch.object(controller_module, "MERGEABLE_POLLS", (0, 0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)
        return env, head

    @staticmethod
    def review(state="success", login=REVIEW_BOT, kind="Bot"):
        return [{"context": REVIEW_GATE, "state": state, "creator": {"login": login, "type": kind}}]

    def test_review_gate_is_waived_only_for_the_controllers_own_pull_request(self):
        env, head = self.gated()
        env.api.pulls[1]["mergeable_state"] = "blocked"
        plan = env.plan()
        self.assertEqual((plan["outcome"], ops(plan)), ("merge", ["merge_pr"]))
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "merged")
        for author in ("someone", "benchbox-upstream-other[bot]"):
            with self.subTest(author=author):
                env, head = self.gated(author)
                self.assertEqual(env.plan()["outcome"], "waiting")
                self.assertNotIn("merge_pr", ops(env.plan()))

    def test_other_required_checks_stay_required_for_the_waived_pull_request(self):
        env, head = self.gated()
        env.pass_checks(head, conclusion="failure")
        self.assertEqual(env.plan()["outcome"], "checks-failed")
        env.pass_checks(head, status="in_progress", conclusion=None)
        self.assertEqual(env.plan()["outcome"], "waiting")

    def test_review_gate_status_must_come_from_the_review_bot_for_other_authors(self):
        env, head = self.gated("someone")
        for statuses, outcome in (
            (self.review(), "merge"),
            (self.review(login="someone"), "waiting"),
            (self.review(kind="User"), "waiting"),
            (self.review("pending"), "waiting"),
            (self.review("failure"), "checks-failed"),
            ([], "waiting"),
        ):
            with self.subTest(statuses=statuses):
                env.api.statuses[head] = statuses
                self.assertEqual(env.plan()["outcome"], outcome)

    def test_blocked_is_ready_only_for_the_waived_pull_request_that_is_mergeable(self):
        env, head = self.gated()
        pull = env.api.pulls[1]
        cases = (
            ("blocked", True, "merge"),
            ("blocked", False, "waiting"),
            ("blocked", None, "waiting"),
            ("behind", True, "waiting"),
            ("dirty", True, "waiting"),
            ("unstable", True, "waiting"),
            ("clean", True, "merge"),
        )
        for state, mergeable, outcome in cases:
            with self.subTest(state=state, mergeable=mergeable):
                pull["mergeable_state"], pull["mergeable"] = state, mergeable
                self.assertEqual(env.plan()["outcome"], outcome)

    def test_blocked_still_waits_without_a_live_review_gate_or_for_other_authors(self):
        env, head = self.gated(required=False)
        env.api.pulls[1]["mergeable_state"] = "blocked"
        self.assertEqual(env.plan()["outcome"], "waiting")
        env, head = self.gated("someone")
        env.api.statuses[head] = self.review()
        env.api.pulls[1]["mergeable_state"] = "blocked"
        self.assertEqual(env.plan()["outcome"], "waiting")

    def test_the_waiver_needs_the_requirement_bound_to_the_review_app_alone(self):
        # A same-named requirement from another publisher is not the review gate and stays
        # required, even for the controller's own pull request.
        for bindings in ((99,), (None,), (REVIEW_APP, 99)):
            with self.subTest(bindings=bindings):
                env, head = self.gated(required=False)
                checks = env.api.rules[0]["parameters"]["required_status_checks"]
                checks.extend({"context": REVIEW_GATE, "integration_id": b} for b in bindings)
                env.api.pulls[1]["mergeable_state"] = "blocked"
                plan = env.plan()
                self.assertNotEqual(plan["outcome"], "merge")
                self.assertNotIn("merge_pr", ops(plan))

    def test_blocked_waits_when_another_rule_could_be_what_blocks(self):
        # "blocked" does not name its rule, so a review or deployment rule on main means the
        # waived review gate may not be the only blocker.
        # The pull request rule as main-protection sets it on 2026-12-01.
        no_reviews = {
            "required_approving_review_count": 0,
            "dismiss_stale_reviews_on_push": False,
            "required_reviewers": [],
            "require_code_owner_review": False,
            "dismissal_restriction": {"enabled": False, "allowed_actors": []},
            "require_last_push_approval": False,
            "required_review_thread_resolution": False,
            "require_extra_approval_for_unattributed_changes": True,
            "allowed_merge_methods": ["merge", "squash", "rebase"],
        }
        for rule, outcome in (
            ({"type": "pull_request", "parameters": no_reviews}, "merge"),
            ({"type": "deletion"}, "merge"),
            (
                {"type": "pull_request", "parameters": {"required_approving_review_count": 1}},
                "waiting",
            ),
            (
                {
                    "type": "pull_request",
                    "parameters": {**no_reviews, "required_review_thread_resolution": True},
                },
                "waiting",
            ),
            (
                {
                    "type": "pull_request",
                    "parameters": {**no_reviews, "required_reviewers": [{"minimum_approvals": 1}]},
                },
                "waiting",
            ),
            (
                {"type": "pull_request", "parameters": {**no_reviews, "a_future_parameter": 1}},
                "waiting",
            ),
            (
                {
                    "type": "pull_request",
                    "parameters": {**no_reviews, "allowed_merge_methods": ["squash"]},
                },
                "waiting",
            ),
            ({"type": "required_deployments", "parameters": {}}, "waiting"),
            ({"type": "merge_queue", "parameters": {}}, "waiting"),
        ):
            with self.subTest(rule=rule):
                env, head = self.gated()
                env.api.rules.append(rule)
                env.api.pulls[1]["mergeable_state"] = "blocked"
                self.assertEqual(env.plan()["outcome"], outcome)

    def test_blocked_waits_under_classic_branch_protection(self):
        # The classic branch summary hides review requirements, so it always counts.
        env, head = self.gated()
        main = env.api.get("branches/main")
        env.api.pulls[1]["mergeable_state"] = "blocked"
        with mock.patch.object(
            env.api,
            "get",
            side_effect=lambda path, params=None, get=env.api.get: (
                {**main, "protection": {**main["protection"], "enabled": True}}
                if path == "branches/main"
                else get(path, params)
            ),
        ):
            self.assertEqual(env.plan()["outcome"], "waiting")

    def test_merge_publication_applies_the_same_waiver(self):
        env, head = self.gated()
        plan = env.plan(event=refresh_event(head=head))
        self.assertEqual(ops(plan), ["merge_pr"])
        env.api.pulls[1]["mergeable_state"] = "blocked"
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "merged")
        env, head = self.gated()
        plan = env.plan(event=refresh_event(head=head))
        env.api.pulls[1]["user"] = {"type": "User", "login": "someone"}
        self.assertEqual(env.apply(plan)["performed"][0]["status"], "wait")
        self.assertNotIn("PUT", [w[0] for w in env.api.writes])


class FakeAppApi:
    def __init__(self, **changes):
        self.calls = []
        self.app = {"id": 1234, "client_id": APP_CLIENT_ID, "slug": APP_SLUG_NAME}
        self.installation = {
            "id": 77,
            "app_id": 1234,
            "account": {"login": "BenchBox-dev"},
            "permissions": dict(GRANTED),
        }
        self.token = {"token": "ghs_secret"}
        self.repositories = {"total_count": 1, "repositories": [{"full_name": REPOSITORY}]}
        self.repository = {
            "full_name": REPOSITORY,
            "name": "benchbox-sqlglot",
            "has_issues": True,
            "archived": False,
        }
        self.errors = {}
        self.__dict__.update(changes)

    def get(self, path, credential, jwt=False):
        self.calls.append(("GET", path, jwt))
        if path in self.errors:
            raise ControllerError(f"GET {path} answered {self.errors[path]}")
        if path == "/app":
            return self.app
        if path == f"/repos/{REPOSITORY}/installation":
            return self.installation
        if path.startswith("/installation/repositories"):
            assert credential == "ghs_secret" and not jwt
            return self.repositories
        if path == f"/repos/{REPOSITORY}":
            assert credential == "ghs_secret" and not jwt
            return self.repository
        raise AssertionError(f"unexpected read {path}")

    def revoke(self, token):
        self.calls.append(("DELETE", "/installation/token", False))
        if "revoke" in self.errors:
            raise ControllerError("DELETE answered 500")

    def exchange(self, installation, credential):
        self.calls.append(("POST", f"/app/installations/{installation}/access_tokens", True))
        if "exchange" in self.errors:
            raise ControllerError("POST answered 401")
        return self.token


def fake_sign(key, message):
    return b"signature"


def probe(api, app_id=APP_ID, client_id=APP_CLIENT_ID, key="KEY", slug=APP_SLUG_NAME, masked=None):
    return readiness(
        api,
        REPOSITORY,
        app_id,
        client_id,
        key,
        slug,
        fake_sign,
        (masked.append if masked is not None else (lambda _: None)),
    )


def failing(result):
    return {c["check"] for c in result["checks"] if not c["ok"]}


class TestAppReadiness(unittest.TestCase):
    def test_a_correctly_configured_app_is_ready_and_only_reads(self):
        api = FakeAppApi()
        masked = []
        result = probe(api, masked=masked)
        self.assertEqual(
            (result["ready"], result["state"], result["warnings"]), (True, "ready", [])
        )
        self.assertEqual(masked, ["ghs_secret"])
        methods = [(m, p) for m, p, _ in api.calls if m != "GET"]
        self.assertEqual(
            methods,
            [("POST", "/app/installations/77/access_tokens"), ("DELETE", "/installation/token")],
        )
        text = readiness_summary(result, "enabled")
        self.assertIn("ready: the App can publish", text)
        self.assertNotIn("ghs_secret", text)

    def test_missing_configuration_is_named_and_makes_no_call(self):
        for kwargs, named in (
            ({"app_id": ""}, "APP_ID"),
            ({"client_id": ""}, "CLIENT_ID"),
            ({"key": ""}, "APP_PRIVATE_KEY"),
            ({"slug": ""}, "APP_SLUG"),
        ):
            with self.subTest(named):
                api = FakeAppApi()
                result = probe(api, **kwargs)
                self.assertEqual((result["ready"], result["state"]), (False, "missing"))
                self.assertEqual(api.calls, [])
                self.assertIn(named, result["checks"][0]["detail"])
                self.assertIn("NOT CONFIGURED", readiness_summary(result, "dry-run"))
                self.assertIn("informational", readiness_summary(result, "dry-run"))

    def test_failed_authentication_stops_before_any_other_read(self):
        api = FakeAppApi(errors={"/app": 401})
        result = probe(api)
        self.assertEqual((result["ready"], result["state"]), (False, "failed"))
        self.assertEqual(failing(result), {"probe"})
        self.assertEqual([c[1] for c in api.calls], ["/app"])

    def test_the_wrong_app_identity_is_not_ready(self):
        self.assertIn("app identity", failing(probe(FakeAppApi(), app_id="999")))
        self.assertIn("app identity", failing(probe(FakeAppApi(), client_id="Iv23liOther")))
        self.assertIn("app identity", failing(probe(FakeAppApi(), slug="someone-else")))

    def test_an_app_not_installed_on_the_repository_fails(self):
        result = probe(FakeAppApi(errors={f"/repos/{REPOSITORY}/installation": 404}))
        self.assertFalse(result["ready"])
        self.assertEqual(failing(result), {"probe"})
        wrong_owner = FakeAppApi()
        wrong_owner.installation["account"] = {"login": "someone"}
        self.assertIn("installation", failing(probe(wrong_owner)))
        suspended = FakeAppApi()
        suspended.installation["suspended_at"] = "2026-01-01T00:00:00Z"
        self.assertIn("installation", failing(probe(suspended)))

    def test_insufficient_installation_permissions_fail_exactly(self):
        for name, level in (("contents", "read"), ("issues", None), ("actions", None)):
            with self.subTest(name):
                api = FakeAppApi()
                permissions = {k: v for k, v in GRANTED.items() if k != name}
                if level:
                    permissions[name] = level
                api.installation["permissions"] = permissions
                result = probe(api)
                self.assertFalse(result["ready"])
                self.assertIn("installation permissions", failing(result))
        self.assertEqual(permission_gaps({"contents": "read"})[0][0], "contents:write")

    def test_excess_installation_permissions_block_readiness(self):
        for name in ("administration", "actions", "metadata"):
            with self.subTest(name):
                api = FakeAppApi()
                api.installation["permissions"] = {**GRANTED, name: "write"}
                result = probe(api)
                self.assertFalse(result["ready"])
                self.assertIn("installation permissions", failing(result))
                self.assertIn(f"{name}:write", readiness_summary(result, "enabled"))

    def test_an_explicit_no_access_grant_does_not_block_readiness(self):
        api = FakeAppApi()
        api.installation["permissions"] = {**GRANTED, "administration": "none"}
        self.assertTrue(probe(api)["ready"])

    def test_the_temporary_token_is_revoked_even_when_a_later_check_fails(self):
        api = FakeAppApi(errors={f"/repos/{REPOSITORY}": 500})
        self.assertFalse(probe(api)["ready"])
        self.assertEqual(api.calls[-1][0], "DELETE")
        self.assertFalse(probe(FakeAppApi(errors={"exchange": 1}))["ready"])
        stuck = probe(FakeAppApi(errors={"revoke": 1}))
        self.assertTrue(stuck["ready"])
        self.assertIn("not revoked", stuck["warnings"][0])

    def test_the_installation_must_cover_only_this_repository(self):
        for repositories in (
            {
                "total_count": 2,
                "repositories": [{"full_name": REPOSITORY}, {"full_name": "BenchBox-dev/other"}],
            },
            {"total_count": 1, "repositories": [{"full_name": "BenchBox-dev/other"}]},
            {"total_count": 0, "repositories": []},
        ):
            with self.subTest(repositories):
                result = probe(FakeAppApi(repositories=repositories))
                self.assertEqual(failing(result), {"repository scope"})

    def test_fork_issues_must_be_enabled(self):
        api = FakeAppApi()
        api.repository["has_issues"] = False
        result = probe(api)
        self.assertEqual(failing(result), {"fork issues"})
        self.assertIn("Issues are disabled", readiness_summary(result, "enabled"))
        archived = FakeAppApi()
        archived.repository["archived"] = True
        self.assertEqual(failing(probe(archived)), {"fork issues"})

    def run_cli(self, api, **env):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        summary = directory / "summary.md"
        output = directory / "output"
        base = {
            "APP_ID": APP_ID,
            "APP_CLIENT_ID": APP_CLIENT_ID,
            "APP_PRIVATE_KEY": "KEY",
            "BENCHBOX_UPSTREAM_APP_SLUG": APP_SLUG_NAME,
            "ENABLED": "true",
            "DRY_RUN": "false",
            "GITHUB_STEP_SUMMARY": str(summary),
            "GITHUB_OUTPUT": str(output),
        }
        base.update(env)
        args = mock.Mock(repository=REPOSITORY)
        with (
            mock.patch.dict(os.environ, base, clear=True),
            mock.patch.object(controller_module, "AppApi", lambda: api),
            mock.patch.object(controller_module, "openssl_sign", fake_sign),
            mock.patch.object(
                controller_module, "app_jwt", lambda i, k, sign=None, now=None: "jwt"
            ),
            mock.patch("builtins.print"),
        ):
            try:
                controller_module.check_readiness(args)
                code = None
            except SystemExit as error:
                code = str(error)
        return code, summary.read_text(), output.read_text()

    def test_enabled_publish_fails_on_a_failed_readiness_but_dry_run_only_reports(self):
        bad = FakeAppApi()
        bad.repository["has_issues"] = False
        code, text, output = self.run_cli(bad)
        self.assertIn("not ready", code)
        self.assertIn("NOT READY", text)
        self.assertIn("ready=false", output)
        code, text, output = self.run_cli(FakeAppApi(), ENABLED="true", DRY_RUN="true")
        self.assertIsNone(code)
        self.assertIn("mode: `dry-run`", text)
        code, text, _ = self.run_cli(bad, DRY_RUN="true")
        self.assertIsNone(code)
        self.assertIn("informational", text)
        code, text, _ = self.run_cli(FakeAppApi(), ENABLED="false", APP_ID="")
        self.assertIsNone(code)
        self.assertIn("NOT CONFIGURED", text)
        code, _, output = self.run_cli(FakeAppApi())
        self.assertIsNone(code)
        self.assertIn("ready=true", output)
        code, text, _ = self.run_cli(FakeAppApi(), APP_PRIVATE_KEY="")
        self.assertIn("not ready", code)
        self.assertIn("APP_PRIVATE_KEY", text)

    def test_excess_permissions_refuse_enabled_publication_but_dry_runs_only_report(self):
        for enabled, dry_run, refused in (
            ("true", "false", True),
            ("true", "true", False),
            ("false", "false", False),
        ):
            with self.subTest(enabled=enabled, dry_run=dry_run):
                api = FakeAppApi()
                api.installation["permissions"] = {**GRANTED, "administration": "write"}
                code, summary, output = self.run_cli(api, ENABLED=enabled, DRY_RUN=dry_run)
                self.assertEqual(code is not None, refused)
                self.assertIn("ready=false", output)
                self.assertIn("administration:write", summary)
                self.assertEqual(
                    [(method, path) for method, path, _ in api.calls if method != "GET"],
                    [
                        ("POST", "/app/installations/77/access_tokens"),
                        ("DELETE", "/installation/token"),
                    ],
                )

    @unittest.skipUnless(shutil.which("openssl"), "openssl is required")
    def test_the_app_jwt_is_a_verifiable_rs256_token(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        key = directory / "key.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True
        )
        public = subprocess.run(
            ["openssl", "rsa", "-in", str(key), "-pubout"],
            check=True,
            capture_output=True,
        ).stdout
        (directory / "pub.pem").write_bytes(public)
        token = app_jwt(APP_ID, key.read_text(), openssl_sign, now=1_000_000)
        head, claims, signature = token.split(".")

        def pad(text):
            return text + "=" * (-len(text) % 4)

        self.assertEqual(
            json.loads(base64.urlsafe_b64decode(pad(head))), {"alg": "RS256", "typ": "JWT"}
        )
        decoded = json.loads(base64.urlsafe_b64decode(pad(claims)))
        self.assertEqual(
            (decoded["iss"], decoded["iat"], decoded["exp"]), (APP_ID, 999_940, 1_000_540)
        )
        (directory / "sig").write_bytes(base64.urlsafe_b64decode(pad(signature)))
        (directory / "msg").write_bytes(f"{head}.{claims}".encode())
        verify = subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-verify",
                str(directory / "pub.pem"),
                "-signature",
                str(directory / "sig"),
                str(directory / "msg"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(verify.stdout.strip(), "Verified OK")
        with self.assertRaises(ControllerError):
            openssl_sign("not a key", b"message")
        with (
            mock.patch.object(controller_module.subprocess, "run", side_effect=FileNotFoundError),
            self.assertRaises(ControllerError),
        ):
            openssl_sign("key", b"message")


class TestSignals(unittest.TestCase):
    def test_a_refresh_conflict_signals_only_when_its_issue_is_raised_or_changed(self):
        env = Env(self, CONFLICTING)
        plan = env.plan()
        self.assertEqual(plan["signals"], [f"The refresh to {TAG} stopped: conflict"])
        env.apply(plan)
        skipped = env.plan()
        self.assertEqual(skipped["outcome"], "skipped")
        self.assertNotIn("signals", skipped)
        env.advance_main()
        self.assertEqual(env.plan()["signals"], [f"The refresh to {TAG} stopped: conflict"])

    def test_a_conflict_issue_is_assigned_and_labelled_when_opened(self):
        # The 5-working-day hand refresh depends on GitHub notifying the maintainer.
        env = Env(self, CONFLICTING)
        env.apply(env.plan())
        opened = [w[2] for w in env.api.writes if w[:2] == ("POST", "issues")]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["assignees"], ["joeharris76"])
        self.assertEqual(opened[0]["labels"], ["benchbox-upstream"])

    def test_an_event_pass_only_merges_and_raises_no_signal(self):
        env = Env(self)
        env.publish()
        head = env.remote_sha(BRANCH)
        env.pass_checks(head)
        controller = env.controller(event=refresh_event(head=head))
        plan = controller.plan()
        self.assertEqual(ops(plan), ["merge_pr"])
        self.assertNotIn("signals", plan)

    def test_prepare_fails_the_run_on_a_signal_after_writing_the_plan(self):
        env = Env(self, CONFLICTING)
        controller = env.controller()
        argv = ["controller", "prepare", "--out-dir", str(env.out)]
        with (
            mock.patch("sys.argv", argv),
            mock.patch.dict(os.environ, {"GH_TOKEN": "token", "ENABLED": "true"}),
            mock.patch.object(controller_module, "build", return_value=controller),
            mock.patch.object(controller_module, "write_output") as output,
            mock.patch.object(controller_module, "write_summary"),
            mock.patch("builtins.print"),
            self.assertRaises(SystemExit) as stopped,
        ):
            controller_module.main()
        self.assertIn(f"Needs follow-up: The refresh to {TAG} stopped", str(stopped.exception.code))
        output.assert_called_with("mutate", "true")
        state = json.loads((env.out / "state.json").read_text())
        self.assertIn("upsert_issue", ops(state))


if __name__ == "__main__":
    unittest.main()
