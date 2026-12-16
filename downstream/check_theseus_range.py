#!/usr/bin/env python3
"""Fail unless every Theseus commit a lock change adopts passed Theseus's review gate.

When ``.github/theseus-lock.json`` moves ``source_commit``, Theseus's own gate
proves only the new locked commit. This check covers the commits in between:
each first-parent commit on Theseus's default branch after the base lock, up to
and including the new one, must be the merge of a pull request whose head has
the same tree and carried a ``review-gate`` success from the ``gate_login`` App
by the time it merged. ``gate_login`` comes from the ``promotion:`` section of
the base branch's ``.github/review.yml``; only when the base names none (the
change that introduces it) is the pull request's own value used.
Any lookup failure fails the check.

Usage: check_theseus_range.py [--base REF]. REF defaults to $BASE_SHA, then
``origin/main``. Set GH_TOKEN or GITHUB_TOKEN to avoid the anonymous API limit.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ".github/theseus-lock.json"
PROMOTION = re.compile(r"^promotion:[ \t]*\n((?:[ \t]+\S.*\n|[ \t]*\n)*)", re.MULTILINE)
GATE_LOGIN = re.compile(
    r"^[ \t]+gate_login:[ \t]*([\"']?)([A-Za-z0-9-]+)\1[ \t]*(?:#.*)?$", re.MULTILINE
)
API = "https://api.github.com"


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def api(path: str) -> object:
    request = urllib.request.Request(API + path, headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def gate_login_of(policy: str) -> str | None:
    section = PROMOTION.search(policy + "\n")
    match = GATE_LOGIN.search(section.group(1)) if section else None
    return match.group(2) if match else None


def statuses(repo: str, sha: str) -> list[dict]:
    found: list[dict] = []
    page = 1
    while True:
        batch = api(f"/repos/{repo}/commits/{sha}/statuses?per_page=100&page={page}")
        found.extend(batch)
        if len(batch) < 100:
            return found
        page += 1


def gated(repo: str, commit: str, tree: str, gate_login: str, branch: str) -> str | None:
    """Return why ``commit`` is not a gated pull request merge, or None."""
    pulls = [
        pull
        for pull in api(f"/repos/{repo}/commits/{commit}/pulls")
        if pull.get("merge_commit_sha") == commit
        and pull.get("merged_at")
        and pull["base"]["ref"] == branch
    ]
    if len(pulls) != 1:
        return f"is not the merge of exactly one pull request into {branch} (found {len(pulls)})"
    pull = pulls[0]
    head = pull["head"]["sha"]
    if api(f"/repos/{repo}/git/commits/{head}")["tree"]["sha"] != tree:
        return f"has a different tree from the head {head[:12]} of #{pull['number']}"
    gate = [
        status
        for status in statuses(repo, head)
        if status["context"] == "review-gate"
        and status["creator"]["type"] == "Bot"
        and status["creator"]["login"] in (gate_login, f"{gate_login}[bot]")
        and status["created_at"] <= pull["merged_at"]
    ]
    if not gate:
        return f"merged #{pull['number']} with no review-gate status from {gate_login} on its head {head[:12]}"
    latest = max(gate, key=lambda status: status["created_at"])
    if latest["state"] != "success":
        return f"merged #{pull['number']} while {gate_login}'s latest review-gate on {head[:12]} was {latest['state']}"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default=os.environ.get("BASE_SHA") or "origin/main")
    args = parser.parse_args()

    new = json.loads((ROOT / LOCK).read_text(encoding="utf-8"))
    old = json.loads(git("show", f"{args.base}:{LOCK}", cwd=ROOT))
    if old["source_commit"] == new["source_commit"]:
        print(f"Theseus lock unchanged at {new['source_commit'][:12]}; no range to check")
        return 0
    base_policy = git("show", f"{args.base}:.github/review.yml", cwd=ROOT)
    gate_login = gate_login_of(base_policy)
    if gate_login is None and "gate_login" in base_policy:
        print(
            "::error::the base .github/review.yml mentions gate_login but no readable promotion.gate_login"
        )
        return 1
    if gate_login is None:
        gate_login = gate_login_of((ROOT / ".github" / "review.yml").read_text(encoding="utf-8"))
        if gate_login is not None:
            print(f"the base policy names no gate_login; using this change's {gate_login}")
    if gate_login is None:
        print("::error::.github/review.yml names no promotion.gate_login")
        return 1
    repo = new["repository"]
    branch = api(f"/repos/{repo}")["default_branch"]

    with tempfile.TemporaryDirectory(prefix="theseus-range-") as scratch:
        clone = Path(scratch) / "theseus.git"
        git(
            "clone",
            "--quiet",
            "--bare",
            "--filter=tree:0",
            "--no-tags",
            "--single-branch",
            "--branch",
            branch,
            f"https://github.com/{repo}.git",
            str(clone),
        )
        for commit in (old["source_commit"], new["source_commit"]):
            git("cat-file", "-e", f"{commit}^{{commit}}", cwd=clone)
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", old["source_commit"], new["source_commit"]],
            cwd=clone,
            check=False,
        )
        if ancestor.returncode != 0:
            print(
                f"::error::{new['source_commit']} does not descend from the base lock's {old['source_commit']}"
            )
            return 1
        commits = git(
            "rev-list",
            "--first-parent",
            f"{old['source_commit']}..{new['source_commit']}",
            cwd=clone,
        ).split()
        trees = {commit: git("rev-parse", f"{commit}^{{tree}}", cwd=clone) for commit in commits}

    errors = 0
    for commit in reversed(commits):
        reason = gated(repo, commit, trees[commit], gate_login, branch)
        if reason:
            errors += 1
            print(f"::error::{repo}@{commit[:12]} {reason}")
        else:
            print(f"{repo}@{commit[:12]}: gated pull request merge")
    if errors:
        return 1
    print(
        f"all {len(commits)} first-parent commits from {old['version']} to {new['version']} passed {gate_login}'s review-gate"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
