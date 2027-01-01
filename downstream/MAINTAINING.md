# Maintaining BenchBox SQLGlot

## Source and release boundaries

The canonical repository is `BenchBox-dev/benchbox-sqlglot`. BenchBox-dev owns
the fork; upstream remains `tobymao/sqlglot`. Keep local `origin` remotes pointed
at `https://github.com/BenchBox-dev/benchbox-sqlglot`.

`main` preserves upstream ancestry and the original `sqlglot/` source layout.
`downstream/patches.json` records the selected upstream tag and commit, every
prepared patch's disposition, and the normalized patches used for refreshes.
Normalized patches include the adaptations and regression tests present in the
fork. Their original source commits remain provenance, rather than being
replayed in place of those adaptations. The reconstruction test must reproduce
the current patch-owned source files exactly.

Use a linked worktree and a named branch. Inspect effective Git identity before
committing. Submit source and tooling changes through pull requests. Never
rewrite consumed `main` commits or immutable tags, including `benchbox-v30.23.0.1`.
The fork retains upstream's seven-Python source and compiled `make check` gates;
the private runtime wheel is pure Python and supports Python 3.11 through 3.14 in CI.

## Review before merge

Every pull request into `main` needs a SHIP verdict from the Theseus reviewer
before it merges. The verdict is posted by the `benchbox-review` GitHub App, the
App BenchBox uses, through `.github/workflows/review-verdict.yml` and
`review-gate.yml`. The review reads `.github/review.yml` and its manifests from
`main`, never from the pull request, so a branch cannot change its own review
rules. `.github/review-guidance.md` holds the fork's review conventions. The
Theseus pin in both callers, their `theseus_ref` and `.github/theseus-lock.json`
must stay one commit; `tests/test_review_wiring.py` checks this.

The omp pin and the reviewer models are not kept here. `consumer.omp_source` in
`.github/review.yml` names BenchBox's `develop` branch, and each review reads
the `omp:` section of BenchBox's `.github/review.yml` and the model overlay it
names at that branch's current commit. A change merged there applies to the next
review here without a pull request in this repository, so change an omp version
or a model, or roll one back, in BenchBox. If the source cannot be read, is
invalid or is not a protected branch, the review stops without a verdict and
nothing merges until BenchBox is fixed.

- The required status is `review-gate`, posted only by the App. Ruleset
  `review-gate` (id 28570526) requires that App-posted status to be a success
  on the exact head being merged. `main-protection` (id 25820829) still
  requires the CI checks. The local review is an optional preflight, never a
  merge rule: an exit 0 does not allow a merge without the hosted success.
  Run it on the head you plan to merge to find problems before the hosted
  review does:

  ```bash
  theseus="$(python3 -I -S .github/theseus-bootstrap.py install --repo . --commit "$(git rev-parse origin/main)")"
  "$theseus" local-review --policy .github/review.yml --trusted-ref origin/main
  ```

  It needs the TypeSafe key (environment or keychain item `TYPESAFE_API_KEY`),
  the local gateway client token and git 2.40 or newer.
- To get a review retried, use one of three ways:
  - Run a sweep, which retries pending and failed reviews and checks the gate's
    health: `gh workflow run review-verdict.yml -R BenchBox-dev/benchbox-sqlglot --ref main -f sweep=true -f reason="<why>"`.
  - Have the owner comment `/review` on the pull request.
  - Push a commit to the pull request branch, which reviews the new head.

  `review-verdict.yml` schedules a sweep every hour (cron `23 * * * *`) and
  `review-gate.yml` at `41 * * * *`, but GitHub starts only a few of them: from
  2026-12-04 to 2026-12-08 each ran about 3 times a day, with gaps of up to 14
  hours. A review that fails for a passing reason (gateway or provider) can
  therefore wait about 14 hours for its automatic retry; every push to `main`
  also runs a sweep. Do not wait for one; use a way above.
- Both callers run on `pull_request_target`, which GitHub blocks by default in
  public repositories since 2026-12-02. The repository Actions policy
  `allow-pull-request-target-review-gate` (id 24394, the same rule BenchBox uses)
  allows that event for `review-verdict.yml` and `review-gate.yml` only; every
  other workflow keeps GitHub's default. If pull request runs of either workflow
  end in `startup_failure` with "GitHub restricts `pull_request_target` on public
  repositories by default", check the policy
  (`gh api repos/BenchBox-dev/benchbox-sqlglot/actions/policies`). Until it is
  fixed, start a review by hand with
  `gh workflow run review-verdict.yml -R BenchBox-dev/benchbox-sqlglot --ref main -f pr=<number> -f head=<sha> -f reason="<why>"`.
- Conflict-free refresh pull requests with an empty drift report, opened by the controller App
  (`benchbox-sqlglot-upstream`) are not reviewed: the `review-gate` ruleset's
  only bypass actor is that App (integration 5650791), and the callers skip the events the App
  sends on its own pull requests. A hand refresh is reviewed like any other change, including
  one pushed to the App's refresh branch: a maintainer's push or comment there runs the review
  and the gate, and the controller no longer merges that head. The guidance limits the review
  to the fork's own changes, not upstream's release.
- Only the owner posts `Stand-in review: APPROVE`, `Review adjudication:` or
  `Review backoff reset:` comments or runs `local-review --adjudicate`. Agents
  dispute a finding with `--rebuttals` and stop on a maintained one.
- `.github/review.yml` also has an `infra:` section for `theseus infra`, which
  creates the `review` environment and delivers its secrets from the owner's
  store. The review itself ignores that section.

## Wheel-only shipping, builds and verification

BenchBox checks in and ships only the pinned, built pure-Python runtime wheel
inside its own published wheel and sdist. It must not check in or unpack the
fork's Python source tree. The private import namespace is
`benchbox._vendor.sqlglot`. There is no separately published `benchbox-sqlglot`
PyPI dependency, trusted publisher or production publication workflow.
Ordinary BenchBox installs and builds consume the packaged wheel bytes:
they never fetch this repository, a Git dependency or a custom index.

From a clean pinned fork checkout with the upstream tag available:

```sh
make benchbox-upstream-tag
uv run --no-project -- python -m downstream.build --out-dir /tmp/benchbox-sqlglot-dist
uv run --no-project -- python -m downstream.verify --dist-dir /tmp/benchbox-sqlglot-dist --full --sdist
```

The output directory must be empty. The builder rejects tracked and untracked
source changes, validates upstream ancestry, and writes one private wheel,
a verification-only sdist and `SHA256SUMS`. Only the wheel is copied into
BenchBox package data. No separate installation or PyPI publication is needed.
Its payload contains UTF-8 Python, static `_version.py`, `py.typed`, original
`LICENSE` and `benchbox_provenance.json`; no bytecode or compiled extensions.
Provenance records schema, distribution, version, upstream/fork commits, commit
timestamp, dirty status, complete patch manifest, canonical repository,
private namespace and SHA256 of every runtime file except provenance itself.

The BenchBox maintainer refresh operation invokes this builder in an explicitly
pinned clean checkout and copies the reviewed wheel, not its extracted files.
Record the exact wheel hash and fork commit with the consumer pin and notices.
Do not build the fork during a normal BenchBox package build.
`--allow-dirty` and verifier `--development` are explicit local diagnostics only;
never ship those artifacts.

BenchBox's real `benchbox._vendor` package extends only its own `__path__` with
the packaged wheel path plus `/benchbox/_vendor`. Standard `zipimport` loads
the private runtime directly from the nested wheel. Do not modify global
`sys.path`, extract source, run pip, install the wheel, or fetch dependencies at
runtime. Resources are read with `importlib.resources`, not filesystem paths.
The original fork sources remain solely in this repository.

Retain native source and compiled checks:

```sh
uv run --no-project --with-editable '.[dev]' -- make check NPROC=2
make benchbox-dist
make benchbox-check
```

`benchbox-check` verifies direct wheel zipimport, then runs the relocated
upstream suite from an installed private wheel outside the checkout and
rebuilds the unpacked verification sdist offline. The pinned setuptools and
wheel dependencies must first be cached; the direct build seeds them and CI
seeds them on its separate runner. Verification compares runtime payloads and
complete wheel bytes, and checks public SQLGlot coexistence, both import
orders, separate plugin groups, pickle/spawn, built-in dialects and both
uninstall directions. The candidate workflow retains artifacts for 30 days;
it cannot publish them. Source-only suite exclusions live in
`downstream/relocate.py`; SQL fixtures are unchanged. `SKIP_INTEGRATION=1`
matches upstream's `make unit` contract.

`make check` runs whatever `mypy` the active environment has, so it cannot show
the errors the other CI interpreter reports. To reproduce CI's style step (the
pre-commit `mypy` hook, `mypy sqlglot tests`) on both interpreters, run:

```sh
downstream/check-mypy.sh
```

It installs the `dev` extras from `setup.py` into a throwaway environment for
each interpreter, so the mypy version follows `setup.py`: mypy 2.4 or newer on
Python 3.11 and unpinned mypy (1.x) on Python 3.9. These mirror the
`run-checks (3.11)` and `run-checks (3.9)` jobs of `Run tests and linter checks`.
The 3.9 run catches what the 3.11 run misses, such as a `re.sub` callback
lambda typed against the bytes overload. Pass interpreter versions to run
others, for example `downstream/check-mypy.sh 3.9`. It exits non-zero if either
run reports errors.

The assembler rewrites imports, enumerated dynamic import paths and doctests.
It preserves local bindings, logger names, SQL text and `sqlglot.meta` /
`sqlglot.anonymous` markers. New module-looking runtime strings fail assembly
until reviewed. Keep allowlists narrow. Never alias `sys.modules['sqlglot']`
or add an upstream fallback. Plugins must explicitly opt into the
`benchbox._vendor.sqlglot.dialects` entry-point group; upstream plugins are not
silently reused.

Before consumer adoption, test BenchBox's wrapper, platform mixin, base
benchmark, SQLite exact arithmetic, Q6 bounds, DDL and TPC-Havoc variants against
the packaged private wheel and installed BenchBox wheel and sdist. The fork
checks do not replace actual consumer packaging checks. Preserve
upstream notices. New semantic changes require separately approved scope.

## Verified wheel delivery

`.github/workflows/benchbox-delivery.yml` (`downstream/delivery.py`) is the only
producer of a verified delivery. Jobs have only `contents: read`, `actions: read`,
`checks: read`, `statuses: read` and `pull-requests: read` permissions; Actions' artifact service uploads verified bundles.
It has no sleeping step, publishes no release, tag or package, and uses no state
branch, registry or database. It runs when any of the
three required push/`main` workflows (`BenchBox distribution`, `BenchBox real engines`,
`Run tests and linter checks`) completes, and on manual dispatch with `source_sha`.
Pending checks end the run quietly without a delivery; the last workflow to finish
delivers. A dispatch treats pending, tooling-only or missing as failure.

**Source.** The delivery source is the first-parent `main` commit that introduced the
manifest version, not a later tooling-only commit: the wheel provenance embeds the
source SHA, so rebuilding a tooling commit would give the same version a different
wheel. A trigger for a later same-version commit delivers nothing. The trusted
publisher commit (`delivery.commit`, the `main` tip running the workflow) is separate
from the source commit (`forkSha`) and is never the source of wheel bytes. v30.29's
release source is `6fd92da9333eb5c9920306237d8c4e4893012c60` even though `main` has since
moved on with the same version.

**Gate.** The producer reads the required status checks that apply to `main`, from
both rulesets and enforced classic branch protection. Every required context and
publisher constraint must be covered by successful jobs from the canonical workflows.
A new uncovered context, a different publisher, or unreadable protection refuses
delivery. At the source SHA each workflow must have a completed successful `push`
run on `main` of this repository (no pull request or synthetic merge), with a GitHub
Actions check suite at that SHA. Its attempt's jobs must exactly equal the jobs and
matrix its workflow file defines at that SHA, all `success`; skipped, missing, extra
or failed jobs refuse. A `workflow_run` trigger must match the discovered run id and
attempt. Every required run is read again just before delivery; a rerun, a new
attempt or a changed conclusion since the gate refuses delivery.
The unexpired canonical `benchbox-sqlglot` artifact is reused without rebuilding.
Its creation time must fall within the successful build upload step of that exact
attempt, not a previous attempt. It must belong to the run, SHA and `main`, match
its recorded zip digest, and contain exactly three flat regular files within size
bounds: wheel, sdist and `SHA256SUMS`. Checksums must agree, and wheel provenance must
match the source manifest, fork SHA, upstream SHA and clean state. Deeper wheel
verification stays in `downstream.verify`.

**One version, one wheel.** Before delivering, the producer lists every run of the
publisher workflow, whatever its current status or commit (main branch, publisher
path, this repository, trigger `workflow_run` or `workflow_dispatch`), and reads each
attempt's jobs, so neither a rerun nor an older publisher can miss a receipt. A successful
job named exactly
`delivered benchbox-sqlglot <version> sha256:<wheel sha256>` is the durable receipt,
which survives artifact and log expiry because job metadata is retained. A different
hash for a delivered version, or a delivered hash under another version, is refused;
a changed product needs a new fork version. A truncated, short-counted or unreadable
history is refused rather than assumed empty. All publisher runs share one
concurrency group that queues rather than replaces pending runs, so conflicting
deliveries cannot race and no completed release trigger is dropped. The `deliver`
job succeeds only after this passes; candidate code does not set its receipt name.

**Review gate.** When `review-gate` is a live required context it must be bound to the
`benchbox-review` App (integration 5201041). It is satisfied when the source is the
merge commit of exactly one pull request merged into `main` and either the newest
`review-gate` status on that pull request's head from `benchbox-review[bot]` is
`success`, or the pull request was opened and merged by the controller's bot
(`<BENCHBOX_UPSTREAM_APP_SLUG>[bot]`, passed from the repository variable; delivery
refuses that path when it is unset). A success from any other creator or app is
ignored. `delivery.json` records the path taken under `reviewGate`.

**Merge commits only.** Delivery needs a merge commit whose second parent is the
reviewed head, so `main` accepts only merge commits: repository settings turn off
squash and rebase merging, and ruleset `main-protection` (id 25820829) allows only
`merge`. A squash or rebase merge writes a commit no review covered, and its version
could never be delivered: on 2026-12-07 #219 was squash-merged, delivery refused
30.38.0.4, and the fix shipped again in #220 as 30.38.0.5. Tidy a branch's commits
before review, not at merge, and use `git log --first-parent main` for one line per
pull request.

**Delivery.** Artifact `benchbox-sqlglot-delivery-a<run attempt>` of the publisher run
(retained 90 days) holds `delivery.json`, the wheel, sdist and `SHA256SUMS`.
`delivery.json` (`schema` 1, `kind` `benchbox-sqlglot-verified-delivery`) carries the
version, `forkSha`, `upstreamSha`, wheel filename/sha256/size, sdist, the source run id,
attempt and artifact id/name/digest, every required check run with its jobs, and the
delivery run id, attempt, trusted commit, receipt `jobName` and the
`api.github.com` run and jobs URLs. A consumer fixes the trusted repository, workflow
path, `main` ref and event itself and confirms the record by reading that run
(`path`, `head_branch`, `conclusion`) and the receipt job from the GitHub API; the
record cannot change its own trust root. Because the record carries the wheel bytes,
it stays verifiable after the original canonical artifact expires.

**Recovery.** An expired or missing canonical artifact, a missing run or an
unavailable history makes the publisher fail with an `::error::` naming the cause: a
fork-owned exception. Rerun the canonical distribution workflow at the same merged
`source` SHA, wait for the required checks to pass again, and the completion triggers
a new delivery attempt (or dispatch `source_sha`). The new record carries the same
version and hash with a new run attempt; an old receipt is never rebound. A different
hash is the conflict above.

**Stranded version.** A rerun only helps when the source commit already has a `push`
run of each required workflow. If the merge that introduced a version never got push
runs (for example, a GitHub incident during the merge), that version can never be
delivered: no rerun or dispatch creates a `push` run, and a dispatch with that
`source_sha` fails with `has no push/main run at <sha> yet`. To confirm, list the runs
at the merge commit with `gh run list -R BenchBox-dev/benchbox-sqlglot -c <sha>`; a
stranded commit shows no `push` runs of `BenchBox distribution`, `BenchBox real
engines` or `Run tests and linter checks`. To recover, merge a pull request that
changes only `version` in `downstream/patches.json` to the next fork version. Its
merge commit gets normal push runs and delivers the same source under the new
version. The stranded version stays in `main`'s history and is never delivered;
consumers skip from the previous delivered version to the new one. On 2026-11-25,
merge commit `e015509a` (#155, 30.35.0.2) was stranded this way and #156 (30.35.0.3,
merge `a27947de`) recovered it.

## Real-engine tests and gap list

Translated SQL is proven by executing it on a real engine wherever one can be
obtained. `.github/workflows/benchbox-engines.yml` runs the engine tests on
in-process engines and service containers, `tests/engines.py` is the shared
helper, and `downstream/engines-requirements.txt` declares the packages (a new file, so
`setup.py` stays untouched and refreshes need no carried patch). The engine files
are `original` manifest entries. A new moved piece adds
its own execution tests with `requires_engine`. Platforms with no engine in CI,
and the evidence that substitutes for them, are listed in
[ENGINE-GAPS.md](ENGINE-GAPS.md); a piece that targets one of them records the
gap in its tracker item. Keep every workflow free of publishing steps and write
permissions; only the upstream controller's `publish` job holds write capability,
through a GitHub App token, as `tests/test_downstream_contract.py` requires.

## Manifest entries

Every downstream change is a `downstream/patches.json` entry:

- `carried`: an edit to an upstream-owned file, including registrations and
  generator changes that reference fork-added code. It has a normalized patch
  under `downstream/patches/`, is replayed on each refresh and is committed as
  `fix: retain <ID>`. Any edit to a file that exists upstream is a carried patch,
  however small.
- `original`: wholly new files that do not exist at the recorded upstream
  commit (for example a new dialect module and its tests). It lists `paths` and
  has no normalized patch; `source` may be a fork commit. Refresh copies the
  files from fork `main` into the candidate as a `feat: retain <ID>` commit
  before later entries are replayed, so carried patches may `depends` on it.
  `original` never covers a file that exists upstream. If an upstream tag adds
  one of an original entry's paths, `candidate` stops for manual reconciliation.
  An original entry that took over carried patches keeps what each one recorded
  with upstream in `upstream_offers`: one item per former entry with its
  `behavior` (the former id), `upstream_state`, `upstream` links, `upstream_reason`
  and `reason`. `sqlite-generator-module` does this for nine SQLite patches.
- `upstreamed` and `excluded` are dispositions only and own no paths.

A path is owned either by `carried` entries or by `original` entries, never both.
Several carried patches may edit the same upstream file; they apply in manifest
order, each against the result of the ones before it (many carried patches edit
`sqlglot/generators/sqlite.py`). The contract test checks this, that original paths
are absent upstream, and that every file that differs from the recorded upstream
commit is owned by an entry, is a normalized patch under `downstream/patches/`, or
is listed in the top-level `infrastructure` array.

`infrastructure` entries (`id`, `paths`, optional `removed`, `reason`) cover fork
maintenance files and fork edits to upstream build and CI files that are not
replayed patches: they survive a refresh through the merge of upstream ancestry,
and a conflict in one stops the refresh for manual resolution. A new such file
or edit needs an entry in the same change.

Every `carried` entry records where it stands with upstream:
`upstream_state` is `not_offered` (no upstream PR yet), `offered` (an upstream
PR or issue exists; `upstream` lists its links and the reason says where it
stands) or `declined` (the fork keeps it by design and does not intend to
offer it, or upstream refused it; a refusal lists its issue or pull request in
`upstream`), with a
non-empty `upstream_reason`. Upstream links must be `tobymao/sqlglot` pull
request or issue URLs. A retired patch becomes `upstreamed` and loses these
fields; `upstreamed` and `excluded` entries keep their `upstream` links.

Before offering a patch upstream, reproduce the problem the way upstream expects
sqlglot to be called: parse, run `qualify` and `annotate_types` with a schema that
types every column involved, then generate. Upstream treats a type-dependent
problem that disappears after annotation as working as expected (tobymao/sqlglot#9384).
Offer only what still fails on that path, say in the issue that the repro annotates
types, and show it on real engines. BenchBox translates without annotating types,
so a fix that the fork needs only because types are missing stays carried and is
not offered.

## The `sqlglot.benchbox` package

`sqlglot/benchbox/` holds engine-neutral expression rewrites that BenchBox calls
with its own gates (column names, table names) as arguments. The package and its
tests are `original` manifest entries because none of the files exist upstream.
A rewrite takes and returns an expression (`copy=True` by default), so the caller
chooses the read and write dialects, and it never names a benchmark, table or
column. Behavior that belongs to one dialect's output (for example the SQLite
date lowering) is a generator change and a carried patch instead.

Adapter rewrites in the same module follow the same rule: `safe_division` is opt-in and
never default, `deduplicate_output_aliases` and `flag_comparisons_to_boolean` take their
gates (the flag column names) as arguments, and `unqualified_tables` only finds the nodes;
the dataset or project that qualifies them stays with the caller. The Databricks generator
drops the ordering of `PRIMARY KEY` columns (Databricks accepts neither `ASC`/`DESC` nor
`NULLS FIRST`/`LAST` there); that edit to an upstream-owned generator is the carried patch
`databricks-primary-key-ordering`. `tests/test_benchbox_adapter_rewrites_engines.py` proves
each rewrite on the engines listed in ENGINE-GAPS.md.

`dialect_rewrites.py` also holds the rewrites that replace text substitution in BenchBox adapters:
`unquote_interval_amounts`, `decimal_literals_to_numeric` and `uppercase_quoted_table_names` for
BigQuery, `array_join_series_to_range` and `enable_block_position_columns` for ClickHouse, and
`split_interval_amount_and_unit` for Databend (generated with the Snowflake dialect). The decimal and
Databend rewrites build `Introducer` nodes to write text their generators cannot, so apply them last.
A statement parsed as a `Command` is left unchanged by all of them.

`sqlglot/benchbox/ddl.py` follows the same rule for DDL: `DdlOptions` and `SingleStoreKeys` are frozen
dataclasses, table names, key columns and type names arrive as arguments, and no table of a benchmark
exists in the fork. The module and `tests/test_benchbox_ddl.py` are the `original` entry `benchbox-ddl`.
`sqlglot/benchbox/layout.py` (`TableLayout`) and `sqlglot/benchbox/ddl_engines.py` (the clause writers) hold
engine-specific DDL: ClickHouse, Doris, StarRocks, Redshift, Spark and Databricks, Hive and Athena, Trino and
Presto, Synapse and Fabric, and PostgreSQL access methods, with `tests/test_benchbox_ddl_engines.py` and
`tests/test_benchbox_ddl_lakehouse.py`; they are the `original` entries `benchbox-ddl-engines` and
`benchbox-ddl-lakehouse`. A dialect is added to `_family` with a builder that returns clause groups in the
target's syntax. BigQuery key enforcement and qualification are not part of it.

Engine rewrites (`sqlglot/benchbox/engine_rewrites.py`, an `original` file with its tests in the
`engine-rewrites` entry) follow the same rule: nothing in them names a benchmark, a query or a table.
The ClickHouse pipeline BenchBox runs after generation is `lowercase_identifiers`,
`decimal_zero_literals`, `safe_division(..., "clickhouse")` and `add_query_settings`; the TPC-DS
Q10/Q35 override is `correlated_exists_to_in` with `expected` set, and the Q58 ambiguity fix is
`qualify_order_by_columns` with the column and source passed in. Which query gets which rewrite, the
identifier patterns and the settings values are BenchBox data. `tests/test_engine_rewrites_execution.py`
runs them on chDB, DuckDB, StarRocks and Doris.

`cast_union_null_columns` is an opt-in helper for PostgreSQL's positional
`UNION` type resolution. The caller supplies output names and target types;
the helper uses first-branch names to find positions and casts only bare
`NULL`s in those positions. It skips chains with star projections or unequal
branch widths. It is not a generator default, a global type inference rule,
or a `UNION BY NAME` lowering. Native `BY NAME` support on engines such as
DuckDB and translation of name-aligned unions to another dialect are separate
behaviors; test the native query and the translated target SQL separately.
The PostgreSQL execution test proves the positional rewrite, not either of
those behaviors. A fork helper's presence does not mean BenchBox core calls
it: the consumer owns rule registration, query selection and column/type
mappings, and a delivered wheel changes none of those by itself.

`sqlglot.benchbox.compat` follows the same rules for the engine-compatibility rewrites (FILTER removal,
alias inlining, column qualification, one-row sources for FROM-less selects, literal-subquery naming, grouped
scalar subqueries, ordered list aggregates). Behavior that belongs to one dialect's output is generator behavior and
a carried patch: `empty-group-by-generator` (a `SUPPORTS_EMPTY_GROUP_BY` flag in the base generator, off for
Snowflake and Spark; SQLite leaves it on, because upstream's SQLite `group_sql` drops the `GROUP BY ()` of a global aggregate and the SQLite generator module rewrites a global `HAVING` into a subquery). The DataFusion generator is a new file, so it needs no patch. `tests/test_benchbox_compat_engines.py` proves each piece on the engines in ENGINE-GAPS.md.
BigQuery rejects a non-default `NULLS FIRST`/`LAST` in the window `ORDER BY` of `FIRST_VALUE`, `LAST_VALUE` and `NTH_VALUE`
unless the frame is an explicit `ROWS` frame; the BigQuery generator drops the clause when the key is also a `PARTITION BY`
key and otherwise sorts on `key IS NULL` first. Upstream does this itself from v30.35.0 (tobymao/sqlglot#9323); before
that it was the carried patch `bigquery-window-nulls-ordering`. A query's own `ORDER BY` keeps its clause.

`sqlglot.benchbox.shapes` and `sqlglot.benchbox.dialect_rewrites` hold the query-shape rewrites BenchBox ran in
`benchbox/utils/query_shape_rewrites.py` and `benchbox/utils/dialect_utils.py` (the `_LOCAL_REWRITES`), the `original`
entry `benchbox-shapes`. Each keeps the name BenchBox's rule `transformer_id` strings use and writes the text BenchBox wrote
(`tests/test_benchbox_shapes.py` and `tests/test_benchbox_dialect_rewrites.py` hold BenchBox's output for each); none names a
benchmark, a table or a column. `date_column_integer_arithmetic` takes the column-name suffix as an argument and
`drop_correlated_scalar_group_by`, `qualify_aggregated_columns` and `alias_outer_table_references` their columns and tables.
A rewrite that overlaps `compat`, `engine_rewrites` or `grouping_sets` writes different text (`FROM DUAL` as a keyword, unquoted
`_dt1` aliases, `UNION ALL` versus a single grouping set, no `ORDER BY` qualification), so it stays a separate function;
replacing one changes BenchBox's output. The Doris and StarRocks generators carry two edits, both on files upstream owns:
`SUPPORTS_EMPTY_GROUP_BY = False` (in `empty-group-by-generator`) and `transforms.eliminate_window_clause` first in their
`Select` preprocessing (`doris-starrocks-named-windows`). A named window is inlined by the generator instead of a rewrite, and
`GROUP BY ()` is dropped by the generator instead of a text edit. BenchBox replaces `TRANSFORMS[exp.Select]` of the Doris,
SingleStore and StarRocks generators at run time to keep `FULL OUTER JOIN` and add QUALIFY elimination; the replacement
list must keep `eliminate_window_clause` for Doris and StarRocks, or the WINDOW clause comes back.

`sqlglot.benchbox.subqueries` is the same kind of module for subquery rewrites: nullability of columns and the schema
arrive as arguments, no table or query of a benchmark exists in the fork, and the module and its two test
files are the `original` entry `benchbox-subqueries`. `decorrelate_subqueries` reuses `decorrelate` and `unnest`
from `sqlglot.optimizer.unnest_subqueries` and replaces only that module's driver loop, so a refresh that changes
their signatures fails at import; keep the loop in step with `unnest_subqueries`.

## The SQLite generator and its drift report

The fork's SQLite output policy (typed-DATE extraction, interval arithmetic, temporal lowering,
exact integer division, DATE integer semantics, grouping sets and moments, date literals, empty
GROUP BY and global HAVING, pivot lowering) is a subclass of upstream's `SQLiteGenerator` in
`sqlglot/generators/sqlite_benchbox.py`, an `original` file in the entry `sqlite-generator-module`
together with its tests. It lives in `sqlglot/generators/` because `sqlglotc` compiles every
file there, and a native (compiled) upstream class cannot be subclassed by an interpreted one:
in `sqlglot/benchbox/` the compiled build fails at import with `interpreted classes cannot
inherit from compiled`. Write it as mypyc requires of a subclass of a native class (a name a
lambda in the class body needs sits at module level, not as a class attribute). The only fork text in upstream's `sqlglot/generators/sqlite.py` is one
line after its last line, the carried patch `sqlite-generator-hook`:

```python
from sqlglot.generators import sqlite_benchbox  # noqa: E402,F401
```

How it takes effect. Upstream's module defines `SQLiteGenerator` and, on its last line, imports
`sqlglot.generators.sqlite_benchbox`. That module imports upstream's module (complete by then, or
about to finish when it was imported first), defines `class SQLiteGenerator(UpstreamSQLiteGenerator)`
and ends with `setattr(upstream, "SQLiteGenerator", SQLiteGenerator)`: a module-global assignment
into `sqlglot.generators.sqlite`, compiled or not. `sqlglot.dialects.sqlite` runs
`from sqlglot.generators.sqlite import SQLiteGenerator` only after that module finished importing,
so `SQLite.Generator` is the fork's subclass, and so is the class `sqlglot/benchbox/division.py`
imports. `tests/test_sqlite_generator.py` asserts this, and that `transpile(..., write="sqlite")`
uses the overrides; it runs in the compiled build too (`make unitc`), where a rebinding that did
not take effect would fail it. `sqlite_benchbox` is a generator module, not a dialect: nothing
registers it, and the same test checks it is absent from `Dialect.classes` and `Dialects`.
Either module may be imported first. No upstream hunk lands near the line, so the refresh never
conflicts there. `git diff <upstream tag> -- sqlglot/generators/sqlite.py` shows only that line
(and the blank lines `ruff format` puts before it). Change SQLite output in the module, never in
upstream's file. The module copies one upstream body, `_date_modifiers`, and marks it
`Mirrors upstream`; keep copies that small and marked.

Git cannot see an upstream change to a method the module overrides, wraps or copies: the module
silently keeps its own version. Two gates stand in for the conflict.

- **Identity gate.** `tests/test_sqlite_identity.py` generates SQLite for every statement of
  `tests/fixtures/sqlite_identity.jsonl` (SQL from sqlglot's identity and optimizer fixtures and
  the fork's SQLite tests, read as default, PostgreSQL, DuckDB, Netezza, SQLite, MySQL, Snowflake
  and BigQuery, limited to cases where the fork's output differs from upstream's or warns) and
  compares the SQL and the unsupported messages with the recording. The first recording came from
  the generator as it was patched into upstream's `sqlite.py`, before the logic moved, so it proves
  the move changed nothing. A difference fails CI. After an intended change, rerecord with
  `python -m tests.test_sqlite_identity --record` and review the fixture diff line by line: every
  changed line is a change in what BenchBox's SQLite output says. The SQLite-against-DuckDB row
  tests (the `requires_engine` tests in `tests/test_sqlite_generator.py`, with the
  other SQLite-against-DuckDB suites in `benchbox-engines.yml`) are the second gate.
  The identity gate leaves out inputs where upstream's own code raises a different exception
  class in the compiled build than in the pure-Python one (a None where a typed operand is
  expected). `python -m tests.sqlite_differential_corpus run <file>` records every input's
  result in one build and `diff` compares two builds, so a fork change that opens a new
  compiled-only exception shows there.
- **Drift report.** `downstream/drift.py` reads the module's own AST: the members it defines
  (methods and class attributes), the `TRANSFORMS` entries it removes, replaces or wraps (every
  `exp.X` in its `TRANSFORMS` and in `Upstream.TRANSFORMS[exp.X]`), the upstream members it calls
  through `self` or `super()`, and the names it imports from upstream's module. It lists each hunk
  of `git diff -U0 <old> <new>` of the upstream file that lands in one of those names (on either
  side of the hunk, so a moved or newly added upstream method of the same name counts), and each
  imported name the new tag no longer defines. A class is an extension only when it takes the
  upstream class's own name; a mixin under another name is not. Print the report for any pair of
  tags with `python -m downstream.refresh drift --from <old tag> --to <new tag>`.
  Replaying v30.35.0 to v30.36.0 lists 11 hunks: nine in members and `TRANSFORMS` entries the module
  replaces, wraps or calls, two in imported names. The prototype's count of 8 came from a
  heuristic that did not record which hunks it counted; `tests/test_downstream_drift.py` pins
  the 11 as listed.

**Refresh.** The controller (`auto`) and the hand path both compute the report. A refresh whose
report is empty goes on as before and its pull request body carries `## Drift report` with the
sentence that nothing was found. A non-empty report makes the refresh not conflict-free: the
controller opens no pull request, raises one issue with outcome `drift` listing the names, and
the tag gets a hand refresh within 5 working days of that issue, like a conflicting tag
(`GUIDANCE` in `downstream/controller.py`). If a pull request for the tag is already open, the
controller recomputes the refresh, finds it is no longer the deterministic one and refuses it, so
nothing merges through the review-gate bypass. The hand refresh pull request goes through the
review gate and its body carries the report under `## Drift report`: `refresh integrate` prints
it after it commits, and `refresh drift` prints it again.

**Reviewer's job.** For each hunk in the report, read the upstream change against the module's
version of the same name and decide one of three things, and record it under the heading:
upstream now does what the override does, so delete or narrow the override (retire the behavior,
and note it in `upstream_offers`); upstream changed something the override must follow, so
update the module; or the change does not affect the fork's output, with the reason. Then run
`tests.test_sqlite_identity`, `tests.test_sqlite_generator`, `tests.dialects.test_sqlite` and the
engine tests. Rerecord the identity fixture only for an output change you intend, and say so in the
pull request. A hunk that removes an imported name stops the module at import, so fix that first.
What the report also follows: a hunk in the upstream `TRANSFORMS` entry of a kind the module overrides by a `<kind>_sql` method (upstream's entry would win over the method), and in the top-level helpers the replaced entries name (`_comparison_sql` for the comparison kinds). What the report cannot see: a change to the base `Generator` in `sqlglot/generator.py` that the
module reaches through `generator.Generator.<name>` or `super()`, and the carried test patch
`sqlite-test-expectations` and the non-SQLite generator patches, which still conflict in the
ordinary way.

## Platform dialects

The fork adds `netezza`, `greenplum`, `vertica`, `datafusion` and `questdb`, each a
subclass of `postgres` (upstream has no dialect with these names). A dialect starts
as a thin subclass and gains behavior only when it is proved against the engine.
Registration (the `Dialects` enum and `DIALECTS`) edits
upstream-owned files and is the carried patch `platform-dialects`; the dialect
modules and their tests are the `original` entry `platform-dialect-modules`.

The QuestDB generator (`sqlglot/generators/questdb.py`, an `original` file) writes the
constructs QuestDB rejects in a form it runs: comma joins become explicit joins,
`x +/- INTERVAL 'n' DAY|MONTH|YEAR` becomes `DATEADD('d'|'M'|'y', +/-n, x)`,
`SUBSTRING(x FROM a [FOR b])` becomes `SUBSTRING(x, a, b)` (the length of `x` when no
length is given) and a CTE column list moves into the query's aliases. Each is proved
by `tests/test_questdb_execution.py` on the `questdb` job's container. Correlated
`[NOT] EXISTS` and `IN (subquery)` conjuncts of a WHERE become joins to derived tables
(distinct keys, or per-key `MIN`/`MAX` for one `<>` correlation), proved against DuckDB
by `tests/test_questdb_subquery_lowering_execution.py`.

The Netezza parser (`sqlglot/parsers/netezza.py`, an `original` file) reads `DATE('now' ...)`
and `JULIANDAY` into portable date nodes, so no target generator needs to know the SQLite
spelling: `JULIANDAY(a) - JULIANDAY(b)` is recognized at the subtraction, and a lone
`JULIANDAY(x)` is `DATEDIFF(DAY, DATE '1970-01-01', x) + 2440588`. The SQLite generator needs two
fixes to write those nodes back (`DATEDIFF` in `DAY` units, and `DATE_SUB`), carried as
`sqlite-date-day-arithmetic`. The Snowflake `REGEXP_REPLACE` group renumbering is the carried patch
`snowflake-regexp-replace-groups`. `tests/test_sqlite_idioms_execution.py` and
`tests/test_regexp_replace_execution.py` execute them.

A whole-day offset of a DATE is written as `DATE(x, 'n DAY')`, not `DATETIME(...)`: SQLite stores
dates as text and `'1998-03-09 00:00:00'` sorts after `'1998-03-09'`, so a `DATETIME` bound dropped
the boundary day of `d BETWEEN <date> - INTERVAL '30' DAY AND ...` (TPC-DS Q21 and Q40). That is the
carried patch `sqlite-day-offset-date`; hour, minute and second offsets keep `DATETIME`.

SQLite divides two INTEGER values with truncation, and a column that looks decimal can hold INTEGER storage, so
no schema-free rule can prove a dividend is not an integer. A division the source marks as possibly truncating
(`typed`: PostgreSQL and Netezza) is therefore written with `CAST(dividend AS REAL)` unless an
operand is already REAL (a decimal literal, a CAST to a real type, `AVG`, arithmetic or a division involving
one) or both operands are integer by syntax (integer literals, CASTs to an integer type, arithmetic over
them), which keep the source's truncating division: `2020 / 3` from PostgreSQL stays 673. That is the
SQLite generator module's `div_sql` (formerly the carried patch `sqlite-exact-integer-division`; TPC-DS Q21's `inv_after / inv_before`
is two integer SUMs); `tests/test_sqlite_generator.py` executes the Q21 shape on SQLite and DuckDB.

Every other target whose `/` truncates integers (the dialects with `TYPED_DIVISION`: PostgreSQL and its family, DataFusion,
Redshift, T-SQL, Fabric, Presto, Trino, Athena, Teradata, Drill and Dremio) needs the same exact quotient for a
Netezza-sourced benchmark query. The Netezza parser marks every `/` it reads (`sqlglot/benchbox/division.py`, `original`
entry `netezza-exact-division`); the base generator's `div_sql` (carried patch `postgres-exact-division`, which also owns the
PostgreSQL and Redshift edits) writes the dividend of a marked division as `CAST(x AS <EXACT_DIVISION_TYPE>)` when the target
dialect has `TYPED_DIVISION`. `EXACT_DIVISION_TYPE` is `DOUBLE` (`FLOAT` on T-SQL), except `DECIMAL` on PostgreSQL,
Greenplum, Materialize and RisingWave, where it is an unconstrained `NUMERIC`; Redshift stays `DOUBLE` because its bare
`DECIMAL` is `DECIMAL(18,0)`. The SQLite rule decides which operands need no cast (decimal literals, REAL casts, `AVG`,
integer-literal-only quotients, which keep source semantics). Only Netezza sources are marked: SQL read as PostgreSQL,
DataFusion, T-SQL and so on is unchanged, and Netezza and Vertica output (`EXACT_MARKED_DIVISION = False`; Vertica's `/`
already returns a `NUMERIC`) keeps its own `/`. Targets whose `/` is already exact (DuckDB, Spark, Snowflake, ClickHouse,
BigQuery, MySQL family, Oracle) write the source's `/` unchanged. `tests/test_netezza_exact_division_engines.py` executes the
TPC-DS Q21, Q78 and Q83 shapes; `downstream/ENGINE-GAPS.md` lists which targets are executed and which are asserted as text.

SQLite rejects a parenthesised operand of `UNION`, `INTERSECT` and `EXCEPT`, so a generator with
`SET_OP_PARENTHESIZED_OPERANDS` off writes `(SELECT ...) EXCEPT (SELECT ...)` as
`SELECT * FROM (SELECT ...) EXCEPT SELECT * FROM (SELECT ...)` (TPC-DS Q87). That is the carried patch
`sqlite-set-operation-operands`; `tests/dialects/test_sqlite.py` executes the shape on SQLite and DuckDB. SQLite
also evaluates a compound select left to right with no operator precedence, and SQLGlot's parser reads an
unparenthesised `a UNION b INTERSECT c` left to right too (INTERSECT does not bind tighter, as in PostgreSQL and
DuckDB). The fork leaves that upstream parser behavior alone; no TPC-H or TPC-DS query mixes the operators
without parentheses.

SQLite has no `ROLLUP`, `CUBE`, `GROUPING SETS` or `GROUPING()`, and no `STDDEV_SAMP`. The SQLite generator
runs `sqlglot.benchbox.grouping_sets.expand_grouping_sets` before it writes SQL: each grouping set becomes one
`GROUP BY` select in a `UNION ALL`, the grouped expressions outside the set read `NULL`, `GROUPING(a, b)`
becomes its integer (the leftmost argument is the high bit) and the empty set drops its `GROUP BY` so it
returns the one grand-total row even on empty input. Window functions, `ORDER BY`, `LIMIT`, `OFFSET` and
`DISTINCT` run over the union in an outer select (TPC-DS Q36, Q70 and Q86 rank over `GROUPING()` and
aggregates; the outer select reads them as hidden columns). A shape the rewrite cannot prove equivalent keeps
its grouping sets and fails loudly on SQLite: a select with `QUALIFY` or named windows, a column that is neither
grouped nor aggregated, an empty set with no aggregate (it would return every row, not one), a window in
`ORDER BY`, and `GROUP BY ALL` or `WITH TOTALS`. `sqlglot.benchbox.moments.expand_moments` writes
`STDDEV`, `STDDEV_SAMP`, `STDDEV_POP`, `VARIANCE` and `VAR_POP` as
`(n * SUM(x*x) - SUM(x)^2) / (n * (n - 1))` (`n * n` for the population forms) over `CAST(x AS REAL)` with
`SQRT(MAX(0.0, ...))`; groups with fewer than two rows divide by zero, which SQLite answers with NULL, as
`STDDEV_SAMP` does. DISTINCT, FILTER and OVER forms warn as unsupported, and `SQRT` needs SQLite built with
`SQLITE_ENABLE_MATH_FUNCTIONS` (the shell enables it by default from 3.35; `SELECT SQRT(4)` tells a build). The generator hook is
the SQLite generator module's `preprocess` (formerly the carried patch `sqlite-grouping-sets`); the modules and `tests/test_benchbox_grouping_sets.py`, which
executes the Q27, Q36 and Q67 shapes and the variances on SQLite against DuckDB, are the `original` entry
`sqlite-grouping-sets-modules`.

SQLite and DataFusion have no `PIVOT`, `UNPIVOT` or `ORDER BY ALL`, and the upstream generator wrote a query
with the pivot dropped (a `PIVOT` returned its unpivoted rows, an `UNPIVOT` returned the literal column names) and
`ORDER BY ALL DESC` read from a Netezza source as a sort on the constant `"ALL"`. `sqlglot.benchbox.pivot.lower_pivots`
now writes a `PIVOT` with one `SUM`, `MIN`, `MAX`, `AVG` or `COUNT` over literal `IN` values as conditional aggregation,
and an `UNPIVOT` of plain columns as a `UNION ALL` (`NULL` inputs excluded unless `INCLUDE NULLS`), both only over a
derived table whose select list has no `*` so the grouping columns are known; `expand_order_by_all` writes
`ORDER BY ALL` (the DuckDB keyword, or the unquoted column `ALL` that Netezza and PostgreSQL read) as one ordinal key
per selected column with the same direction and null placement. Any other pivot (a table or CTE source, several
aggregates, `GROUP BY`, `DISTINCT`, a subquery `IN` list, multi-column `UNPIVOT`) raises `UnsupportedError` from the
generator at every `unsupported_level`, so BenchBox records a failed query instead of a wrong result. The SQLite hook
is the SQLite generator module's `preprocess` (formerly the carried patch `sqlite-pivot-lowering`); the module, the DataFusion generator hook and
`tests/test_benchbox_pivot.py`, which executes each shape on SQLite and DataFusion against DuckDB, are the `original`
entry `pivot-lowering`. PostgreSQL and the other generators that map `Pivot` to `no_pivot_sql` still drop it with a
warning.

`sqlglot.benchbox.series.lower_series_selects(expression, dialect)` (an `original` file, entry `series-select-lowering`)
follows the same rule: the alias and both bounds come from the query, and no table or benchmark is named. It writes
`SELECT unnest(generate_series(lo, hi)) AS n` as a recursive CTE on SQLite, `numbers()` on Doris, a digit cross join on
SingleStore (no series function, no table function), table functions on Snowflake, BigQuery, QuestDB and StarRocks, and
`generate_series(lo, hi)` without `unnest` on PostgreSQL; any other dialect raises `ValueError`, so the caller gates by
dialect. BenchBox keeps its transaction-control handling (isolation levels) outside the fork. The QuestDB generator writes
`exp.CurrentTimestamp` without a precision as `now()` (`platform-dialect-modules`, no patch because the file is an original).

Behavior that belongs to one dialect's output stays a generator change and a carried patch.
`extract-day-epoch-generators` writes `EXTRACT(DOW FROM x)` and `EXTRACT(EPOCH FROM (a - b))` in the BigQuery, Spark
(and so Databricks), SingleStore, SQLite and Snowflake generators; `sqlglot/benchbox/extract_parts.py` (`original`
entry `extract-parts`) only finds the two shapes. The SingleStore difference is `TIMESTAMPDIFF(SECOND, b, a)`: before the
patch SingleStore wrote the MySQL form `UNIX_TIMESTAMP((a - b))`, which subtracts two datetimes as numbers.
`vector-similarity-functions` reads DuckDB's `ARRAY_DISTANCE` and `ARRAY_COSINE_SIMILARITY` into `EuclideanDistance`
and a new `CosineSimilarity` expression (`array=True` records the DuckDB spelling, which reads fixed-size arrays) and
writes them for SingleStore as `EUCLIDEAN_DISTANCE` and the `DOT_PRODUCT` cosine formula; DuckDB writes the `ARRAY_` and
`LIST_` spellings back. `tests/test_benchbox_vector_functions.py` runs the formula on DuckDB (`ARRAY_INNER_PRODUCT` for
`DOT_PRODUCT`) against the native function.

`sqlglot.benchbox.documents.native_documents(expression, columns, copy=True)` (an `original` file, entry `benchbox-documents`) is how
BenchBox reads document columns natively. A parsed `v:a` can mean JSON text or a `VARIANT`, so the caller names the document
columns: extractions (`->`, `->>`, `GET_PATH`, `JSON_EXTRACT`, `v:a`) whose operand is one of them become
`JSONExtract(variant_extract=True, requires_json=True)` with the meta flag `native_document`, a scalar read becomes
`CAST(<extraction> AS TEXT)` (the shape Snowflake's `v:a::string` parses to), and `CAST(<text> AS JSON)` becomes `ParseJSON`, and every `ParseJSON` in the tree gets the same flag.
Only flagged nodes change (extractions and `ParseJSON`; Spark also needs version 4.0 or later, older versions keep the JSON-text form; a safe parse, Snowflake `TRY_PARSE_JSON`, is native only on Spark as `TRY_PARSE_JSON(x)`, and ClickHouse and Doris keep their old output for it): Snowflake colon syntax parsed from SQL keeps writing JSON-text functions in every dialect. The
carried patch `native-document-generators` makes seven generators write them natively: Spark `VARIANT_GET(data, '$.a', 'string')` and
`PARSE_JSON(x)` (Databricks keeps `data:a`, Snowflake keeps `GET_PATH`), PostgreSQL `data ->> 'a'` and `data #>> '{a,b}'` (a typed read
casts the text, since `CAST(data -> 'n' AS INT)` fails on `json`), Redshift `data.a[0]` (`enable_case_sensitive_identifier` must be on for
keys with upper case; the generator quotes them), ClickHouse `CAST(data.a AS Nullable(T))` for typed reads, `COALESCE(CAST(data.a.b AS Nullable(String)), nullIf(toString(data.^a.b), '{}'))` for text reads (the caret goes before the whole path) (a `JSON` column stores leaf paths, so `data.a` is NULL for an object; arrays are 1-based and have no `^` form, so a path with a subscript reads leaves only) and `CAST(x AS JSON)`; a raw read (`data -> 'a'`) and a key with a dot keep the `JSONExtractRaw` text function, which returns `''` for a missing key, Doris `CAST(data['a']['b'] AS T)` and `CAST(x AS VARIANT)` (no array subscript: reported as
unsupported) and BigQuery `JSON_VALUE(data, '$.a')` / `JSON_QUERY`. Doris 4.1.3 parses `CAST(text AS VARIANT)`; the Doris
documentation says 4.1.4 added `PARSE_TO_VARIANT` and that later releases keep the text of a cast as a VARIANT string, so the Doris writer
needs revisiting when the pinned image moves past 4.1.3. A missing key and a JSON `null` both read as SQL `NULL` for a scalar read on every
engine; a raw read keeps the JSON `null` on Spark and PostgreSQL only (`RawNullReads` in `tests/test_benchbox_documents_engines.py`).
`tests/test_benchbox_documents_engines.py` creates the native column type and runs the reads on PySpark, chDB, PostgreSQL and Doris.

`ansi` and `standard` are not dialects the fork provides, and the fork has no alias
dialects. The caller resolves them before calling SQLGlot: BenchBox's platform
registry maps `ansi` and `standard` (and every platform name) to a dialect that
exists. `Dialect.get_or_raise` raises `ValueError` for an unknown name, and the
fork never falls back to `postgres` silently.

## Upstream refresh

The maintainer reviews upstream promptly for correctness or security fixes.
`.github/workflows/benchbox-upstream.yml` (`downstream/controller.py`) owns the
whole upstream lifecycle in this repository: it runs daily, on
`workflow_dispatch` and when a required workflow of a refresh pull request
finishes, discovers a newer final upstream tag, refreshes
deterministically, opens the fork pull request, merges it once the required checks
pass, and raises fork issues for failures. BenchBox core holds no fork credential
and no upstream logic. The controller never releases or submits upstream PRs;
wheel delivery stays with `benchbox-delivery.yml`, which runs after the merged
refresh's required workflows succeed.

**Timing.** The fork controller is scheduled for 05:41 UTC, but GitHub starts
it late or not at all. From 2026-12-01 to 2026-12-07 it ran 6 times for 7 daily
slots: 0.7, 9, 9, 12, 19 and 24 hours after 05:41, and the 2026-12-03 slot never
ran. Consecutive runs were 24 to 32 hours apart, so an upstream tag published
just after a run waits up to about 32 hours for its refresh to start. To start
it at once, run
`gh workflow run benchbox-upstream.yml -R BenchBox-dev/benchbox-sqlglot --ref main -f dry_run=false -f retry=false`.
After the fork delivers a wheel, BenchBox
core's `sqlglot-delivery.yml` checks for it when a `Trunk` run started by a
push to `develop` completes. The next such completion can start adoption
without waiting for cron. From 2026-11-28 to 2026-12-05, `Trunk` ran 63 times
on `develop` pushes, and GitHub started only 10 of 28 scheduled delivery
runs. Core still schedules delivery checks at :37 past 00, 06, 12 and 18 UTC
as a fallback when `develop` is quiet; from 2026-12-04 to 2026-12-08 about 2 of
the 4 daily slots ran, up to 18 hours apart. Start it by hand with
`gh workflow run sqlglot-delivery.yml -R BenchBox-dev/BenchBox --ref develop -f dry_run=false -f retry=false`.

**Consumer boundary.** The fork stops at a verified wheel delivery; BenchBox's
`SQLGlot delivery` workflow on `develop` verifies the receipt and wheel against
the current pin, prepares an adoption, and can publish and arm the core PR
through core's own rules. Successful CI and review completions on adoption
branches can prompt another arming check. A green fork delivery is not proof
that core adopted the wheel, and a core dry run or prepared artifact is not
proof of publication or merge. For unattended evidence, check the fork's
delivery receipt, the core workflow and the actual adoption PR separately.
For a hand refresh or hand adoption, record the manual steps and their checks
as such; do not count them as unattended runs.

Core reports translated query changes on the adoption PR and in
`translation-changes.json`. If core refuses adoption because expected baseline
outcomes changed, review the evidence in core and use its hand-adoption path
only for approved changes. Do not re-record expected outcomes to make
automation pass. A held adoption needs a maintainer; the delivery workflow
does not lift a person's hold or re-arm after one.

Refresh itself is `python -m downstream.refresh auto --tag TAG --work-dir DIR
--report FILE` in a clean checkout of `main`. `auto` fetches the tag, builds the
candidate and the integration branch exactly as the steps below do (with no
retirements) and follows the upstream base version in the fixtures and docs. It
exits 0 with `status: refreshed`, or exits 3 with `status: conflict` (a carried
patch does not apply, or changes nothing because upstream may already contain it;
the report names it, its files and git's error) or `status: failed`. `failed`
covers any other stopped step, and it includes a refresh that would change the
active workflows under `.github/workflows/`, which `auto` leaves for a human to
read before anything runs them. In both failing cases it removes the worktrees
and branches it created. It refuses to start, removing nothing, when either
`refresh/candidate-X`, `refresh/upstream-X` or its work directory already
exists, so run it in a clean clone or after deleting your manual branches.
`candidate` and `integrate` refuse the same way when their `--path` or `--branch`
already exists, and exit with a message rather than a traceback; a worktree that
cannot be created leaves no branch behind. A `candidate` that stops on a carried
patch keeps its worktree so the conflict can be resolved there. `integrate`
refuses a candidate commit with a hunk that adds only blank lines: such a hunk,
left by a hand resolution, would be written into the normalized patch and anchor
it on unrelated upstream lines, and the contract tests refuse it in any carried
patch.

**Controller jobs.** `prepare` runs with `contents`, `pull-requests`, `issues`,
`checks` and `statuses` read-only, no secrets, on trusted `main`: it reads GitHub,
runs discovery and `auto`, and uploads `state.json` (the plan) and
`refresh.bundle`. It never has the App credential, so nothing it executes on
upstream-influenced data can write. `publish` runs only when the kill switch is on,
the run is not a dry run and the plan has actions. It checks out trusted `main`,
downloads the artifact, fails closed with a clear error when the App secrets are
missing, mints a GitHub App token with `actions/create-github-app-token` (pinned
to a full commit SHA), and applies the plan. Every action re-reads live state first
and refuses on a mismatch: main moved, branch moved, marker changed, the bundle's
head or tree differs from the plan, or the bundle changes workflows. The workflow
runs in one serialized group (`cancel-in-progress: false`, `queue: max`). The
workflow `GITHUB_TOKEN` stays read-only; the App token is the only write
capability, as `tests/test_downstream_contract.py` requires.

For a read-only discovery check, run `uv run --no-project -- python -m downstream.refresh latest`.
It compares the manifest's tag with the highest numeric final `vX.Y.Z` tag in
the upstream repository. Discovery does not replay patches or prove a refresh
is safe. There is no upstream-`main` probe, staged-patch queue, or separate
refresh workflow to run. Use the controller's default dry-run dispatch to
inspect the plan, and use the hand refresh below when it reports a conflict or
drift.

**Merge on check completion.** The workflow also triggers on `workflow_run`
(`completed`) of the three required workflows for branches `refresh/upstream-*`, so
a passing refresh merges as soon as its last required check finishes, without a
dispatch or the next daily run. The event is untrusted and is only a nudge: the
`prepare` job runs only for a successful `pull_request` run whose repository and
head repository are this one and whose branch is `refresh/upstream-X.Y.Z`
(`event_refusal` repeats those checks), always checks out trusted `main`, and never
runs the pull request's code. The pass then re-reads everything live (pull request,
ownership marker, deterministic proof, hold labels, the required set and every
required check on the exact head, merge state) like a scheduled pass, and keeps only
the `merge_pr` action: an event never refreshes, pushes, opens or edits a pull
request or raises an issue. An event whose branch is not the current refresh
branch, whose head is not the pull request's live head, or whose pull request is
stale, held, draft or unproven plans nothing; the daily run still reconciles. An
event pass honors the kill switch and the publication-failure suppression, and
`publish` re-checks the pull request, head, base and checks before the head-bound
merge. A merge state that GitHub has not yet computed is polled for a few seconds
before the pass waits. Each retry revalidates the pull request's target, open and
draft state, holds, head and ownership marker, the current main commit and all
required checks; becoming mergeable never overrides a changed authority check.

**App readiness.** The `readiness` job is isolated and trusted: it checks out
`main`, has `contents: read` only, never downloads the plan and never runs refresh
output. It runs on a dispatch (so a dry run reports it) and before any enabled
publish. It uses the App credential only to authenticate and to GET: it signs an
App JWT with `openssl` and reads `/app` (the id and slug match the configuration),
`/repos/{repository}/installation` (installed on this repository's owner, not
suspended, and the installation grants only contents, pull-requests and issues
write, checks, statuses and actions read, and GitHub's mandatory metadata read).
Missing permissions, excess permissions and higher-than-intended levels block
readiness; explicit no-access entries do not grant a capability. The probe then
exchanges the JWT for a read-only installation token on all of the installation's
repositories (an authentication POST; a downscoped token would not prove what the
installation grants), reads `/installation/repositories` (exactly this repository)
and the repository (`has_issues` on, not archived), and revokes the token. The summary names
each check and every missing secret or variable. When the mode is `enabled` a
failed or missing result fails the job and `publish` does not run, so nothing is
mutated; in a dry run or with the kill switch off the result is informational. The
job needs the secrets listed under **Credentials** below and no other permission.

**Kill switch and dry run.** Nothing is mutated unless the repository variable
`BENCHBOX_UPSTREAM_ENABLED` is exactly `true` (default off). A manual dispatch
defaults to `dry_run: true`; scheduled runs are never dry runs. Dry runs, and runs
with the variable unset, still compute and print the plan in the job summary and
perform zero hosted mutations (no push, pull request, merge, issue or label
change). `retry: true` re-attempts an input that already failed.

**Credentials.** The App is installed on this repository only, with
contents, pull-requests and issues write and checks, statuses and actions read.
It must not be a bypass actor of any ruleset or branch protection. Configure the
secrets `BENCHBOX_UPSTREAM_CLIENT_ID` (the App's client ID, which mints the
publisher's token), `BENCHBOX_UPSTREAM_APP_ID` (the numeric id, which the readiness
check compares with the App) and `BENCHBOX_UPSTREAM_APP_PRIVATE_KEY`, and the
variables `BENCHBOX_UPSTREAM_ENABLED` and `BENCHBOX_UPSTREAM_APP_SLUG` (the App's
slug; its issues are authored by `<slug>[bot]`) in this repository. The controller
adopts, updates and closes only open issues authored by that login that carry its
marker, and refuses to mutate when the slug is unset. It never changes rulesets,
branch protection or auto-merge settings.

**Ownership.** A branch name or author is never authority. A pull request is the
controller's only when all of these hold: the head is on this repository, the body
carries exactly one `<!-- benchbox-upstream {...} -->` marker recording (tag, base
`main` SHA, head SHA, tree), the head SHA equals the recorded one (or the recorded
pending update during a re-refresh), and recomputing the deterministic refresh for
that tag and base `main` SHA yields the same tree and the same two parents as the
head. A branch with no pull request (a push that was interrupted before the pull
request opened) is adopted by the same tree and parent proof. Anything else, such
as a human commit on top, a draft, a closed pull request, a `no-auto-merge` or
`hold` label, or a foreign branch, is left untouched and reported; all but draft
and held also raise an issue.

**Reconciliation.** Each pass is derived only from GitHub refs, pull requests and
issues; there is no state branch or database. With no branch, the refresh is
pushed and the pull request opened. If the recorded base is no longer `main`, the
refresh is recomputed, the branch is lease-pushed in place and the marker updated
(a pending marker is written first so an interrupted update recovers). The pull
request merges only when it is open, not draft, not held, targets `main` of this
repository, based on the current `main`, every required check on `main` (rulesets and enforced classic protection,
read as `downstream/delivery.py` reads them) succeeded on the exact head, each
required publisher of a check satisfying its own obligation, and the merge state is clean
(or `blocked` only by the waived review gate, as the next paragraph says). The merge uses the `merge`
method (preserving upstream ancestry), bound to the exact head SHA. It uses no bypass,
except the review-gate bypass the ruleset grants the controller App for its own refresh.
Pending or not yet reported checks wait for the next pass.

**Review gate.** Where a ruleset requires the `review-gate` commit status from the
`benchbox-review` App (integration 5201041) and from it alone, the controller waives it
only for a pull request authored by its own bot login (`<slug>[bot]`; the controller App
is the ruleset's bypass actor), and every other required check stays required. For such
a pull request a `blocked` merge state is accepted as ready only when every other
required check succeeded, GitHub reports it mergeable, and main's live rules hold
nothing else that could block (no required reviews, thread resolution, deployments,
merge queue or other rule); any other non-clean state waits. A merge GitHub refuses
is reported by the normal failure path. Pull requests by
anyone else need the newest `review-gate` status from `benchbox-review[bot]`, read from
the per-commit status list, to be a success.

**Issues.** A conflict, a drift (see the SQLite generator section), a failure or a refusal opens or updates one fork issue per
tag, keyed by (tag, base `main` SHA, outcome) in a marker and authored by the App.
A failure while preparing the plan once the tag and base are known (a GitHub or
git read error) becomes outcome `prepare-failed`: `prepare` still uploads the plan
and exits non-zero so the run is red, `publish` reports the keyed issue, and later
runs skip the unchanged input until the tag or `main` changes, `retry` is set or the
issue is closed. Failures before the tag and base are known fail the run without an
issue. A publication refusal or GitHub write error (a rejected push, a moved branch, a
failed API call) is reported the same way with outcome `publish-refused` or
`publish-failed` and the job still exits non-zero; if the issue itself cannot be
written the job fails with both errors.
An unchanged failed input is skipped on later runs until the tag or `main`
changes, `retry` is set, or the issue is closed. A healthy pull request, an
up-to-date `main` or a successful refresh closes it.

**Issue routing.** Every refresh issue the controller opens is assigned to
`joeharris76` and labelled `benchbox-upstream`, so GitHub notifies the
maintainer when it appears. Assignment and labelling happen in `publish` when
the issue is created; updates leave them as they are.

**Tag-only refresh.** The controller refreshes only onto final upstream tags. A
carried patch that conflicts with a tag is resolved by hand at tag time, on a
branch with a different name from the controller's `refresh/upstream-X` (see
Recovery below). A conflict-free tag with an empty drift report reaches BenchBox
with no one acting. A conflicting tag opens one issue (outcome `conflict`; a tag with a
non-empty drift report, outcome `drift`) and
gets a hand refresh within 5 working days of that issue, using the steps below. A
later tag supersedes an unresolved one: refresh by hand onto the newest tag, close
the older issue, and count the 5 working days from the newest tag's issue. The
hand refresh pull request body carries a fixed section, `## Hand refresh effort`,
with three lines: `Conflicts:` (the number of carried patches that did not apply
cleanly), `Patches touched:` (their ids) and `Hands-on minutes:` (the time spent
by hand, from the issue to the opened pull request).

**Run status.** A pass that first raises a `conflict`, `drift` or `failed` refresh issue,
or changes its key (a new tag or `main` commit, or a `retry` dispatch), still
writes its plan and then fails `prepare`, so the run is red once and `publish`
writes the issue. Passes that skip the unchanged input stay green. An event pass
never fails on this. With the kill switch off no issue is written, so every
scheduled pass that finds the problem is red.

 **Recovery.** To hold a refresh, add the `no-auto-merge` label or mark the pull
request draft. To resolve a conflict, refresh by hand with the steps below on a
branch with a different name. Merge only after the hosted SHIP verdict and
required CI pass on the exact hand-refresh head; the controller then sees
`main` current. To discard a stuck refresh, close its pull request, delete its
branch, close the issue, and dispatch with `dry_run: false`. The repository deletes a pull
request's branch when it merges, so merged `refresh/upstream-X` branches do not
accumulate. To pause everything, set
`BENCHBOX_UPSTREAM_ENABLED` to anything but `true`.

1. Fetch the chosen upstream tag and record its commit. Review upstream changes
   and every carried, upstreamed and excluded disposition. New capabilities
   need separate approved scope. Identify patches that upstream now replaces
   and retain their equivalence tests.
2. Create a disposable rebased source candidate. For example:

   ```sh
   git fetch upstream tag v30.41.0
   uv run --no-project -- python -m downstream.refresh candidate \
     --tag v30.41.0 --path ../sqlglot.refresh-candidate \
     --branch refresh/candidate-30.41.0
   ```

   Repeat `--retire PATCH_ID` for reviewed retirements (carried patches only).
   The helper materializes `original` files and applies the normalized carried
   patches in manifest order, one commit per entry, and stops on conflicts.
   Patches apply strictly (`git apply` without `--3way`), as in CI: a patch whose
   context changed stops rather than merging, because a three-way merge depends on
   which base blobs the checkout holds and can merge cleanly but wrongly. While
   resolving a conflict by hand, `--three-way` lets git three-way merge each patch;
   review every merged hunk, because the result becomes the new normalized patch and
   must replay strictly (the reconstruction test replays the whole series that way).
   A patch that is already present on the tag is reported as one to retire. Resolve
   conflicts explicitly, preserve one `fix: retain PATCH_ID` (carried) or
   `feat: retain ID` (original) commit per retained entry, apply the remaining patches in order, and review all adaptations.
   Never substitute an older original patch for the normalized patch. Run the
   source and compiled checks on this candidate.
3. Create a descendant integration branch from current fork `main`:

   ```sh
   uv run --no-project -- python -m downstream.refresh integrate \
     --tag v30.41.0 --candidate refresh/candidate-30.41.0 \
     --path ../sqlglot.refresh-integration --branch refresh/hand-30.41.0
   ```

   For each retired patch, repeat `--retire 'PATCH_ID=reviewed upstream evidence
   and equivalence result'`. This merges upstream ancestry, then reconciles
   the union of previously carried and original source paths to the verified
   candidate.
   That union includes retired paths so old implementations cannot reappear.
   Unrelated conflicts stop for explicit resolution. The command updates the
   manifest and normalized patches and commits the integration result.
4. In the integration worktree, check the manifest, exact candidate-owned source
   tree, inherited workflow safety and excluded patch decisions. Run source,
   compiled, installed-artifact, reproducibility and prospective consumer
   checks. Record conflict count, test runtime and actual maintainer effort.
   Put the conflict count, the patches touched and the hands-on minutes in the
   pull request body under `## Hand refresh effort`, as the Tag-only refresh
   paragraph above describes, and the drift report `integrate` printed under
   `## Drift report` with your decision for each hunk.
   Before merging, compare the candidate version with live fork `main` and
   other open release-changing PRs so two different runtime payloads do not
   claim the same version. Use a merge commit, then look for the verified
   delivery from the required `push` runs on that merge SHA. Do not build a
   later same-version commit as a replacement.

The local Git fixture exercises two refresh cycles and an upstream replacement
that retires a carried patch. Final source must match the candidate on every
previously patch-owned path. Keep normal merge ancestry; merging a rebased
series alone onto an old fork history can resurrect a retired patch.

An empty carried patch set and passing upstream equivalence tests trigger an
owner decision about retiring the fork. Namespace migration is a separate
consumer change. Previously declined patches do not require new upstream PRs.

## Rollback

For initial adoption, revert the complete BenchBox adoption PR to restore its
public SQLGlot dependency, lockfile and imports; test that restoration in
isolation. Subsequently restore the previous tested wheel together
with its matching fork pin, wheel hash, provenance, notices and consumer lockfile. Rebuild
and exercise the BenchBox wheel and sdist before merging rollback. Never move
an immutable fork tag or replace runtime files without their provenance.
