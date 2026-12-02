from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from downstream import drift
from downstream.build import ROOT, git

BASE_VERSION_FILES = (
    "downstream/MAINTAINING.md",
    "downstream/README.md",
    "downstream/ci-constraints.txt",
    "downstream/smoke.py",
    "downstream/verify.py",
)
FOLLOW_UP_EXIT = 3


class RefreshConflict(Exception):
    def __init__(self, entry: str, paths: list[str], detail: str = ""):
        self.entry = entry
        self.paths = paths
        message = (
            f"Carried patch {entry} does not apply cleanly: {', '.join(paths) or 'no files merged'}"
        )
        super().__init__(f"{message}\n{detail}" if detail else message)


def command(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], check=check)


def manifest(root: Path) -> dict:
    return json.loads((root / "downstream/patches.json").read_text())


def clean(root: Path) -> None:
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Refresh operations require a clean source tree")


RETAINED = {"carried", "original"}


def carried(data: dict, retired: set[str]) -> list[dict]:
    patches = [p for p in data["patches"] if p["status"] == "carried"]
    if not retired <= {p["id"] for p in patches}:
        raise ValueError("Only currently carried patches may be retired")
    return [p for p in data["patches"] if p["status"] in RETAINED and p["id"] not in retired]


def subject(entry: dict) -> str:
    prefix = "fix" if entry["status"] == "carried" else "feat"
    return f"{prefix}: retain {entry['id']}"


def owned_paths(data: dict) -> list[str]:
    return sorted({path for p in data["patches"] if p["status"] in RETAINED for path in p["paths"]})


def validate_tag(root: Path, data: dict, tag: str) -> str:
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("Select an explicit upstream X.Y.Z tag")
    if tuple(map(int, tag[1:].split("."))) <= tuple(
        map(int, data["upstream"]["tag"][1:].split("."))
    ):
        raise ValueError("Refresh tag must be newer than the recorded upstream base")
    return git(root, "rev-parse", "refs/tags/" + tag + "^{commit}")


def check_originals(root: Path, sha: str, entries: list[dict]) -> None:
    for entry in entries:
        if entry["status"] == "original":
            existing = [
                path
                for path in entry["paths"]
                if command(root, "cat-file", "-e", f"{sha}:{path}", check=False).returncode == 0
            ]
            if existing:
                raise ValueError(
                    f"Original files now exist upstream; reconcile {entry['id']} manually: "
                    + ", ".join(existing)
                )


def try_patch(
    destination: Path, entry: dict, patch_path: Path, three_way: bool = False
) -> RefreshConflict | None:
    # Strict by default: a three-way merge depends on which base blobs the checkout holds, so a
    # local replay could succeed where CI fails, and a "clean" merge can still be wrong.
    applied = subprocess.run(
        ["git", "-C", str(destination), "apply", *(["--3way"] if three_way else []), "--index"]
        + [str(patch_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    already_present = RefreshConflict(
        entry["id"],
        [],
        "The patch changes nothing on this upstream tag, so upstream may already contain it; "
        "retire it with a reviewed reason instead of carrying an empty patch.",
    )
    if applied.returncode:
        reverse = ["git", "-C", str(destination), "apply", "--check", "--reverse", str(patch_path)]
        if subprocess.run(reverse, capture_output=True, check=False).returncode == 0:
            return already_present
        conflicted = git(destination, "diff", "--name-only", "--diff-filter=U").splitlines()
        if not conflicted:
            conflicted = sorted(
                set(re.findall(r"^error: (.+): patch does not apply$", applied.stderr, re.M))
            )
        return RefreshConflict(entry["id"], conflicted, applied.stderr.strip()[-1000:])
    if command(destination, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return already_present
    return None


def apply_entry(
    root: Path, destination: Path, entry: dict, head: str, three_way: bool = False
) -> None:
    if entry["status"] == "original":
        command(destination, "checkout", head, "--", *entry["paths"])
    else:
        patch_path = root / entry["patch"]
        if not patch_path.is_file():
            raise ValueError(f"Missing normalized patch: {patch_path}")
        failure = try_patch(destination, entry, patch_path, three_way)
        if failure:
            raise failure
    command(destination, "commit", "--allow-empty", "-m", subject(entry))


def add_worktree(root: Path, destination: Path, branch: str, start: str) -> None:
    taken = occupied(root, [destination], [branch])
    if taken:
        raise ValueError("Refusing to start: these already exist: " + ", ".join(taken))
    added = subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "-b", branch, str(destination), start],
        capture_output=True,
        text=True,
        check=False,
    )
    if added.returncode:
        discard(root, destination, branch)
        raise ValueError(
            f"Could not create the worktree {destination} on {branch}: {added.stderr.strip()[-500:]}"
        )


def candidate(
    root: Path, tag: str, destination: Path, branch: str, retired: set[str], three_way: bool = False
) -> None:
    clean(root)
    data = manifest(root)
    sha = validate_tag(root, data, tag)
    entries = carried(data, retired)
    head = git(root, "rev-parse", "HEAD")
    check_originals(root, sha, entries)
    add_worktree(root, destination, branch, sha)
    for entry in entries:
        apply_entry(root, destination, entry, head, three_way)
    print(
        f"Candidate source ready at {destination}; resolve any conflicts explicitly and run source checks"
    )


def blank_only_hunks(content: bytes) -> list[str]:
    found: list[str] = []
    header: str | None = None
    added: list[str] = []
    for line in [*content.decode("utf-8", "replace").splitlines(), "diff --git end"]:
        if line.startswith(("diff --git", "@@")):
            if header and added and not any(text.strip() for text in added):
                found.append(header)
            header = line if line.startswith("@@") else None
            added = []
        elif header and line.startswith("+"):
            added.append(line[1:])
    return found


def follow_base_version(destination: Path, old_tag: str, new_tag: str) -> None:
    old, new = old_tag.removeprefix("v"), new_tag.removeprefix("v")
    for name in BASE_VERSION_FILES:
        path = destination / name
        if path.is_file():
            text = path.read_text()
            updated = replace_base_version(text, old, new, markdown=name.endswith(".md"))
            if updated != text:
                path.write_text(updated)
                command(destination, "add", "--", name)


def replace_base_version(text: str, old: str, new: str, markdown: bool) -> str:
    """Replace the upstream base version `old` with `new`.

    A fork version such as `30.36.0.2` is never touched. In Markdown only code is rewritten,
    fenced blocks and inline code spans, so history written in prose keeps the versions it
    records; other files are pins throughout.
    """
    version = re.compile(rf"(?<![\d.]){re.escape(old)}(?!\d|\.\d)")

    def bump(fragment: str) -> str:
        return version.sub(new, fragment)

    def bump_span(span: re.Match[str]) -> str:
        return bump(span.group(0))

    if not markdown:
        return bump(text)
    lines = []
    fenced = False
    for line in text.splitlines(keepends=True):
        if re.match(r"\s*(```|~~~)", line):
            fenced = not fenced
            lines.append(line)
        elif fenced:
            lines.append(bump(line))
        else:
            lines.append(re.sub(r"`[^`\n]*`", bump_span, line))
    return "".join(lines)


def integrate(
    root: Path,
    tag: str,
    candidate_ref: str,
    destination: Path,
    branch: str,
    retirements: dict[str, str],
) -> None:
    clean(root)
    data = manifest(root)
    sha = validate_tag(root, data, tag)
    candidate_sha = git(root, "rev-parse", candidate_ref + "^{commit}")
    command(root, "merge-base", "--is-ancestor", sha, candidate_sha)
    paths = owned_paths(data)
    changed = set(git(root, "diff", "--name-only", sha, candidate_sha).splitlines())
    if not changed <= set(paths):
        raise ValueError("Candidate includes changes outside the reviewed patch source paths")
    entries = carried(data, set(retirements))
    if any(not reason.strip() for reason in retirements.values()):
        raise ValueError("Retirement requires a reviewed reason and upstream evidence")
    commits = git(
        root, "rev-list", "--reverse", "--no-merges", f"{sha}..{candidate_sha}"
    ).splitlines()
    if len(commits) != len(entries):
        raise ValueError("Candidate must contain exactly one reviewed commit per retained entry")
    for entry, commit in zip(entries, commits):
        if git(root, "show", "-s", "--format=%s", commit) != subject(entry):
            raise ValueError("Candidate commit order does not match the manifest")
    contents = {
        patch["id"]: subprocess.check_output(
            [
                "git",
                "-C",
                str(root),
                "diff",
                "--binary",
                commit + "^",
                commit,
                "--",
                *patch["paths"],
            ]
        )
        for patch, commit in zip(entries, commits)
        if patch["status"] == "carried"
    }
    padded = {key: hunks for key, value in contents.items() if (hunks := blank_only_hunks(value))}
    if padded:
        raise ValueError(
            "Candidate commits add hunks of only blank lines, which would anchor carried patches "
            "on unrelated upstream context; remove them from the candidate: "
            + "; ".join(f"{key} {', '.join(hunks)}" for key, hunks in padded.items())
        )
    add_worktree(root, destination, branch, "HEAD")
    merge = command(destination, "merge", "--no-ff", "--no-commit", sha, check=False)
    conflicts = set(git(destination, "diff", "--name-only", "--diff-filter=U").splitlines())
    if conflicts - set(paths) or (merge.returncode and not conflicts):
        raise ValueError(
            "Upstream merge needs manual resolution outside the patch-owned source paths: "
            + (", ".join(sorted(conflicts - set(paths))) or "no conflicted files reported")
        )
    if paths:
        command(
            destination,
            "restore",
            "--source",
            candidate_sha,
            "--staged",
            "--worktree",
            "--",
            *paths,
        )
        command(destination, "diff", "--exit-code", "--cached", candidate_sha, "--", *paths)
    previous_tag, previous_sha = data["upstream"]["tag"], data["upstream"]["sha"]
    follow_base_version(destination, data["upstream"]["tag"], tag)
    data["upstream"]["tag"] = tag
    data["upstream"]["sha"] = sha
    data["version"] = tag[1:] + ".1"
    for patch, commit in zip(entries, commits):
        if patch["status"] != "carried":
            continue
        (destination / patch["patch"]).write_bytes(contents[patch["id"]])
        command(destination, "add", "--", patch["patch"])
    for patch in data["patches"]:
        if patch["id"] in retirements:
            command(
                destination,
                "rm",
                "--quiet",
                "--ignore-unmatch",
                "--",
                patch["patch"],
            )
            patch["status"] = "upstreamed"
            patch["reason"] = retirements[patch["id"]].strip()
            for key in ("upstream_state", "upstream_reason", "patch", "paths", "depends"):
                patch.pop(key, None)
    (destination / "downstream/patches.json").write_text(json.dumps(data, indent=2) + "\n")
    command(destination, "add", "--", "downstream/patches.json")
    command(destination, "commit", "-m", f"chore: refresh SQLGlot from upstream {tag}")
    print(
        f"Integration source equals candidate on {len(paths)} patch-owned paths; run all artifact and consumer checks"
    )
    print(
        "\nPut this section in the refresh pull request body:\n\n"
        + drift.render(drift.report(root, previous_sha, sha), previous_tag, tag)
    )


def newest_tag(root: Path) -> tuple[str, str]:
    data = manifest(root)
    response = subprocess.check_output(
        ["git", "ls-remote", "--tags", data["upstream"]["repository"], "refs/tags/v*"], text=True
    )
    tags = []
    for line in response.splitlines():
        sha, ref = line.split()
        match = re.fullmatch(r"refs/tags/v(\d+)\.(\d+)\.(\d+)", ref)
        if match:
            tags.append((tuple(map(int, match.groups())), ref.removeprefix("refs/tags/"), sha))
    if not tags:
        raise ValueError("The upstream repository lists no final release tags")
    _, tag, sha = max(tags)
    return tag, sha


def is_newer(tag: str, than: str) -> bool:
    return tuple(map(int, tag[1:].split("."))) > tuple(map(int, than[1:].split(".")))


def latest(root: Path) -> None:
    data = manifest(root)
    tag, sha = newest_tag(root)
    print(
        json.dumps(
            {
                "current": data["upstream"],
                "latest_tag": tag,
                "tag_object": sha,
                "refresh_available": is_newer(tag, data["upstream"]["tag"]),
            },
            indent=2,
        )
    )


def discard(root: Path, path: Path, branch: str) -> None:
    if path.exists():
        remove = ["git", "-C", str(root), "worktree", "remove", "--force", str(path)]
        subprocess.run(remove, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    delete = ["git", "-C", str(root), "branch", "-D", branch]
    subprocess.run(delete, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def occupied(root: Path, paths: list[Path], branches: list[str]) -> list[str]:
    taken = [str(path) for path in paths if path.exists()]
    for branch in branches:
        if (
            command(
                root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False
            ).returncode
            == 0
        ):
            taken.append(branch)
    return taken


def changed_workflows(root: Path, integration: Path) -> list[str]:
    head = git(root, "rev-parse", "HEAD")
    names = git(integration, "diff", "--name-only", head, "HEAD", "--", ".github/workflows")
    return names.splitlines()


def auto(root: Path, tag: str, work_dir: Path) -> dict:
    version = tag.removeprefix("v")
    candidate_branch = f"refresh/candidate-{version}"
    integration_branch = f"refresh/upstream-{version}"
    candidate_path = work_dir / "candidate"
    integration_path = work_dir / "integration"
    report: dict = {"tag": tag, "branch": integration_branch}
    taken = occupied(
        root,
        [candidate_path, integration_path],
        [candidate_branch, integration_branch],
    )
    if taken:
        report.update(
            status="failed",
            step="preflight",
            detail="Refusing to start: these already exist and would be removed or clobbered: "
            + ", ".join(taken),
        )
        return report
    step = "fetch"
    found: list[drift.Finding] = []
    try:
        clean(root)
        repository = manifest(root)["upstream"]["repository"]
        command(root, "fetch", "--no-tags", repository, "tag", tag)
        step = "candidate"
        candidate(root, tag, candidate_path, candidate_branch, set())
        step = "integrate"
        integrate(root, tag, candidate_branch, integration_path, integration_branch, {})
        step = "inherited-workflows"
        workflows = changed_workflows(root, integration_path)
        if workflows:
            raise ValueError(
                "Upstream changes the active workflows of this repository, which would run on the "
                "refresh pull request before anyone reads them; review them against the workflow "
                "rules in MAINTAINING.md and refresh by hand: " + ", ".join(workflows)
            )
        step = "drift"
        found = drift.report(
            root, manifest(root)["upstream"]["sha"], validate_tag(root, manifest(root), tag)
        )
    except RefreshConflict as conflict:
        report.update(
            status="conflict",
            step=step,
            entry=conflict.entry,
            paths=conflict.paths,
            detail=str(conflict),
        )
    except (subprocess.CalledProcessError, ValueError) as error:
        report.update(status="failed", step=step, detail=str(error))
    else:
        refreshed = manifest(integration_path)
        old_tag = manifest(root)["upstream"]["tag"]
        report.update(
            # Git found no conflict, but upstream changed code the fork's modules override,
            # wrap or copy: that refresh gets a hand review like a conflicting one.
            status="drift" if found else "refreshed",
            worktree=str(integration_path),
            version=refreshed["version"],
            upstream_sha=refreshed["upstream"]["sha"],
            entries=len(carried(refreshed, set())),
            drift=[item.summary() for item in found],
            drift_report=drift.render(found, old_tag, tag),
        )
        if found:
            report.pop("worktree")
            report.update(step="drift", detail=drift.summarize(found))
    discard(root, candidate_path, candidate_branch)
    if report.get("status") != "refreshed":
        discard(root, integration_path, integration_branch)
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("latest")
    drifting = commands.add_parser(
        "drift", help="print the drift report between two upstream tags or commits"
    )
    drifting.add_argument("--from", dest="old", required=True)
    drifting.add_argument("--to", dest="new", required=True)
    automatic = commands.add_parser("auto")
    automatic.add_argument("--tag", required=True)
    automatic.add_argument("--work-dir", type=Path, required=True)
    automatic.add_argument("--report", type=Path, required=True)
    for action in ("candidate", "integrate"):
        sub = commands.add_parser(action)
        sub.add_argument("--tag", required=True)
        sub.add_argument("--path", type=Path, required=True)
        sub.add_argument("--branch", required=True)
        sub.add_argument("--retire", action="append", default=[])
        if action == "integrate":
            sub.add_argument("--candidate", required=True)
        else:
            sub.add_argument(
                "--three-way",
                action="store_true",
                help="let a person resolving a conflict three-way merge the carried patches",
            )
    args = parser.parse_args()
    if args.action == "latest":
        return latest(ROOT)
    if args.action == "drift":
        try:
            found = drift.report(ROOT, args.old, args.new)
        except subprocess.CalledProcessError as error:
            sys.exit(f"drift stopped: git could not read {args.old} or {args.new}: {error}")
        print(drift.render(found, args.old, args.new), end="")
        return
    if args.action == "auto":
        report = auto(ROOT, args.tag, args.work_dir.resolve())
        args.report.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
        sys.exit(0 if report["status"] == "refreshed" else FOLLOW_UP_EXIT)
    try:
        if args.action == "candidate":
            candidate(
                ROOT,
                args.tag,
                args.path.resolve(),
                args.branch,
                set(args.retire),
                args.three_way,
            )
        else:
            retirements = dict(value.split("=", 1) for value in args.retire)
            integrate(ROOT, args.tag, args.candidate, args.path.resolve(), args.branch, retirements)
    except RefreshConflict as conflict:
        sys.exit(
            f"{conflict}\nResolve it in {args.path.resolve()}, then continue as MAINTAINING.md describes."
        )
    except (subprocess.CalledProcessError, ValueError) as error:
        sys.exit(f"{args.action} stopped: {error}")


if __name__ == "__main__":
    main()
