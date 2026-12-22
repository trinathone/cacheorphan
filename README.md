# cacheorphan: your cache saved where nobody can restore it

GitHub Actions caches are ref-scoped. A run reads caches from its own ref and from the default branch (a PR run also reads its base branch), and nothing else. So a cache saved by a `pull_request` run lives on `refs/pull/N/merge`, and only reruns of that PR can restore it. A cache saved on a feature or stack branch is invisible to sibling branches and to `main`.

Those orphan entries still count against the repo cache quota (10 GB default, LRU eviction). Enough of them and they evict the default-branch cache every PR actually reads. A workflow that only runs on `pull_request` never warms the default branch at all.

`cacheorphan` is a single-file, stdlib-only Python CLI. It is offline and read-only. It has two commands:

- `scan` statically reads your workflow files and flags cache saves that no later run can restore.
- `audit` reads a `gh api /repos/O/R/actions/caches` export and tells you how much of the quota is orphaned.

Output is deterministic and sorted.

## Evidence

All primary sources, Dec 18 to 22, 2026.

- **Dec 19, 2026, mrveiss/AutoBot-AI issue 23497.** The apt archive cache misses on every stack run. The exact key exists 3 times, 71 MB each, saved Dec 19 22:10, 22:52 and 23:46 UTC on `refs/heads/stack/20261219-2347`, `stack/20261220-0047` and `stack/20261220-0142`. Caches are branch-scoped, so a run reads its own ref and the default branch only. Each run uploads another 71 MB that no later run can read. The venv caches hit only because a main-ref entry from Dec 17 matched. The next lockfile change saves from a stack ref, and every later stack run misses.
- **Dec 21, 2026, irsync-dev/irsync issue 1073.** The main cache set was about 12.5 GB against the 10 GB limit. After a `Cargo.lock` change, fresh main caches were evicted within the hour. 4 of 13 PR runs that day had jobs with no cache. The musl check took 35 minutes instead of about 20.
- **Dec 21, 2026, ardia-browser/ardia issue 12803.** A live audit showed 10.83 GB of cache, above the 10 GB cliff, with duplicate rotating prefixes and caches saved on PRs.
- **GitHub docs (caching dependencies).** Runs restore caches from the current branch or the default branch. PR runs also restore from the base branch. A run cannot restore child or sibling branch caches. A PR-created cache is scoped to the merge ref, and only reruns of that PR can restore it. Many PR caches can take most of the storage and trigger eviction.

## Why existing tools miss it

Checked live on Dec 22, 2026:

- **actionlint** checks syntax and expressions. It does not check cache scope.
- **zizmor cache-poisoning** checks untrusted keys in release workflows and cache-mode. It does not check orphan scope or default-branch warming.
- **`gh cache list`** shows entries after the fact and mostly hides the ref.

No static checker was found that flags cache saves reachable only on refs nobody else can restore. No tool was found with the name cacheorphan.

## Demo

`cacheorphan scan fixtures/demo` prints exactly this (it is `fixtures/expected.txt`, byte for byte):

```
cacheorphan scan
default branch: main
workflows: 4, composite actions: 0, cache saving steps: 4

.github/workflows/ci.yml
  line 12  high   ORPHAN-PR-SAVE  job test step 2 (actions/cache@v4)
      saves on pull_request; the entry lands on refs/pull/N/merge and only reruns of that PR can restore it

.github/workflows/pr-only.yml
  line 2  high   NO-DEFAULT-WARM  
      workflow saves cache but no trigger can run it on main (no push including it, no schedule, no workflow_dispatch); the shared cache is never warmed by it
  line 11  high   ORPHAN-PR-SAVE  job lint step 2 (actions/setup-node@v4)
      saves on pull_request; the entry lands on refs/pull/N/merge and only reruns of that PR can restore it

.github/workflows/volatile.yml
  line 12  medium BRANCH-IN-KEY  job build step 2 (actions/cache@v4)
      key contains github.ref_name; every ref saves its own copy
  line 12  medium ORPHAN-BRANCH-SAVE  job build step 2 (actions/cache@v4)
      saves on push to non-default branches; sibling branches and main cannot restore it
  line 12  high   VOLATILE-KEY  job build step 2 (actions/cache@v4)
      key contains github.sha; a new entry is saved on every run

verdict: BLOCK (4 high, 2 medium, 0 low)
```

`cacheorphan audit fixtures/caches.json` on the sample export (7 entries) reports:

```
total: 9.00 GiB (9663676416 bytes), 90.0% of quota
orphan (pull merge + other branch): 7.50 GiB (8053063680 bytes), 75.0% of quota
duplicate keys under multiple refs: 1, wasted 2.00 GiB (2147483648 bytes)
status: ORPHAN-HEAVY
```

The duplicate is `Linux-npm-aaa111`, saved under `refs/heads/main`, `refs/heads/stack/x` and `refs/pull/41/merge`. The main copy is kept and the other two count as wasted. The exit code is 1.

## What it checks

| Rule | Severity | Fires when |
| --- | --- | --- |
| `ORPHAN-PR-SAVE` | high | A saving step is reachable on `pull_request` and is not gated to the default branch. The entry lands on `refs/pull/N/merge`. |
| `ORPHAN-BRANCH-SAVE` | medium | A saving step is reachable on push to non-default branches (push with no branch filter, or a branches list with non-default names or wildcards) and is not gated to the default branch. |
| `NO-DEFAULT-WARM` | high | The workflow saves a cache but no trigger can run it on the default branch (no push including it, no schedule, no `workflow_dispatch`). A `workflow_call` trigger counts as unknown, so it is not flagged. |
| `VOLATILE-KEY` | high | The key contains `github.sha`, `github.run_id`, `github.run_number` or `github.run_attempt`. A new entry is saved every run. |
| `BRANCH-IN-KEY` | medium | The key contains `github.ref`, `github.ref_name`, `github.head_ref` or `github.base_ref`. |
| `STATIC-KEY` | medium | The key has no `${{ }}` expression at all, so the immutable entry can never be updated. |
| `NO-RESTORE-KEYS` | low | The key uses `hashFiles` but there is no `restore-keys`. |
| `COMPOSITE-UNKNOWN` | low | A saving step sits inside a composite action with no default-branch gate. The caller's ref decides the scope. |

Verdict is `BLOCK` if any finding is high, `WARN` if any is medium or low, otherwise `OK`.

What counts as a saving step:

- `actions/cache` and `actions/cache/save`. `actions/cache/restore` does not save, and `actions/cache` with `lookup-only: true` does not save.
- `actions/setup-node`, `setup-python`, `setup-java` and `setup-ruby` with a `cache:` input that is not empty, `false` or `none`.
- `actions/setup-go`, which caches by default, so a missing `cache` input counts as saving.
- `Swatinem/rust-cache`.

What counts as gated to the default branch: a step or job `if` such as `github.ref == 'refs/heads/main'`, `github.ref_name == 'main'`, or a schedule event check. `cache-mode: read` or `none` at workflow or job level suppresses saving.

Scanned files: `.github/workflows/*.yml|yaml` and `.github/actions/*/action.yml|yaml` under the path you give, or the path itself if it is a workflow file or directory.

## Usage

```
python3 cacheorphan.py scan [path] [--default-branch main] [--json] [--quiet] [--strict]
python3 cacheorphan.py audit <caches.json> [--default-branch main] [--quota-gb 10] [--json]
```

### scan

`path` defaults to `.`. `--quiet` prints only the verdict line. `--json` emits JSON.

| Exit code | Meaning |
| --- | --- |
| 0 | Verdict OK or WARN |
| 1 | Verdict BLOCK, or WARN with `--strict` |
| 2 | Usage error, path not found, or no workflows found |

### audit

Export the cache list, then audit it:

```
gh api /repos/OWNER/REPO/actions/caches --paginate > caches.json
python3 cacheorphan.py audit caches.json
```

Input is either an object with an `actions_caches` list or a bare list. Each entry needs `key`, `ref`, `size_in_bytes` and `last_accessed_at`. Refs are classed as default branch, pull merge, other branch or tag. The report gives counts and bytes per class, orphan bytes (pull merge plus other branch), percent of quota, and duplicate keys saved under multiple refs with the bytes wasted.

| Exit code | Meaning |
| --- | --- |
| 0 | Orphan share is at most 50 percent of quota and the total is within quota |
| 1 | Orphan share is over 50 percent of quota, or the total is over quota |
| 2 | Unreadable input or a quota that is not positive |

## The fix pattern

Restore everywhere, save only on the default branch, and make sure the default branch gets warmed on push or schedule.

```yaml
on:
  push:
    branches: [main]
  pull_request:
  schedule:
    - cron: "0 5 * * *"

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - id: deps
        uses: actions/cache/restore@v4
        with:
          path: ~/.npm
          key: npm-${{ hashFiles('package-lock.json') }}
          restore-keys: npm-
      - run: npm ci
      - if: github.ref == 'refs/heads/main' && steps.deps.outputs.cache-hit != 'true'
        uses: actions/cache/save@v4
        with:
          path: ~/.npm
          key: npm-${{ hashFiles('package-lock.json') }}
```

PR and branch runs read the `main` entry through the restore step and never write an orphan. The `push` to `main` and the `schedule` keep the shared entry fresh. `cacheorphan scan` treats the gated save step as clean.

## Honest limits

- The YAML parser handles a subset, indentation-based, with no third-party library.
- Expressions are not evaluated. Gating is recognised by pattern (`github.ref == 'refs/heads/<default>'`, `github.ref_name`, schedule checks), so an unusual gate can be missed.
- Reusable workflow callers are not traced.
- Matrix jobs are not expanded.
- The default branch is assumed to be `main` unless you pass `--default-branch`.
- `scan` is static and `audit` needs an export you make yourself. Neither one queries GitHub.

## Tests

74 tests, `unittest`, stdlib only, using temp dirs. They cover the parser, each rule, gating, cache-mode, setup actions, audit math, exit codes and JSON output.

```
python3 -m unittest discover -s tests
```

## Install

One file, no dependencies beyond the Python standard library. Copy `cacheorphan.py` into your repo or onto your `PATH` and run it with `python3`.

## License

MIT, copyright Thrinath Reddy. See [LICENSE](LICENSE).
