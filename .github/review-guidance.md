# Reviewer guidance

benchbox-sqlglot conventions for the automated reviewer. They add to the review template's rules for origin, blast radius and one defect per location; they never narrow those rules, and no entry below excludes a gate path, a soundness path or a data path from review.

benchbox-sqlglot is a soft fork of [tobymao/sqlglot](https://github.com/tobymao/sqlglot). It carries a small set of patches on top of an upstream release tag and ships the `benchbox-sqlglot` wheel that BenchBox vendors. `downstream/patches.json` lists every fork change: `carried` patches (stored as `downstream/patches/<id>.patch` and replayed onto each new upstream tag), `original` fork-only files, `upstreamed` and `excluded` entries, and `infrastructure` files. `downstream/MAINTAINING.md` is the runbook. Tooling in `downstream/*.py` refreshes the fork onto new upstream tags (`refresh.py`, `controller.py`) and delivers the wheel (`delivery.py`).

## Failure modes to catch

- Generated SQL that changes for a dialect the change does not name, or a change of output without a test that executes the new SQL on the engine (the SQLite, DuckDB and other engine tests) or a cited engine document. Translation must keep the source query's semantics: row counts, NULL handling, integer versus decimal division, date versus timestamp arithmetic, and ordering.
- A carried patch file under `downstream/patches/` that does not match the source change it records, or a source change to an upstream file that no `carried` or `original` entry in `downstream/patches.json` owns.
- A test loosened, skipped or deleted to make a change pass, or an expected output re-recorded in the same change that alters it without an explanation of why the new output is right.
- Refresh and delivery tooling: a change that lets an unverified source reach a delivered wheel, widens what the controller may merge, reads a write credential in a job that runs upstream or pull-request code, or makes local checks behave differently from CI.
- A workflow change that uses an unpinned action (anything but a full 40-hex commit), widens `permissions`, adds `secrets: inherit`, or runs pull-request code in a `pull_request_target` or secret-bearing job. The Theseus pin in the caller workflows, `theseus_ref` and `.github/theseus-lock.json` must stay one commit.
- Runbook text in `downstream/MAINTAINING.md` that no longer matches the tooling it describes.

## Refresh pull requests

A pull request titled `chore: refresh SQLGlot from upstream v<version>` moves the fork onto a new upstream tag. Most of its diff is upstream's own release, which is out of scope: do not raise findings on upstream code. Judge only the fork's part:

- the carried patch files and `downstream/patches.json` (patches retired, rewritten or newly conflicting);
- conflict resolutions, where a carried patch had to be rewritten to apply to the new tag: the rewritten patch must keep the patch's stated behaviour and its tests;
- the version files and the runbook;
- for a refresh the drift report sent to a hand review: the `## Drift report` hunks, the decision recorded for each, and any change to `sqlglot/generators/sqlite_benchbox.py` or `tests/fixtures/sqlite_identity.jsonl`. These are the fork's part even though the hunks are upstream code: compare each hunk with the module's version of the same name.

## Theseus lock changes

From Theseus 0.3.x on, the reviewer reads the lock diff, not the Theseus source (Theseus decision 0001, amendment of 2026-12-03). The pinned release's merged pull request must have passed Theseus's gate on a reviewer verdict, which may include owner rulings, not a stand-in or an exempt pass. For commits between locked releases, the fork relies on Theseus's own gate and branch ruleset: the lock check verifies ancestry, not a reviewer verdict for each intervening commit. It still verifies the source, delta and wheel hashes. The fork does not vendor a matcher at `_project/scripts/soundness_paths.py`, so the lock does not pin one.

For pull requests in this fork, Theseus 0.3.7 lets the owner, as an attester, withdraw any open finding on the latest `SHIP WITH FIXES` head without dispute rounds, including on the owner's own pull request. See [the review runbook](../downstream/MAINTAINING.md) for who may post rulings.

## Do not flag

- Formatting, import order and lint style that Ruff and mypy already enforce.
- Code that only moved in from upstream in a refresh pull request.
- Commit author, committer or attribution trailers.
- Pull request size, branch layout or stack depth.
