# cacheorphan build brief, Dec 22 2026 credit-burn wave 3B

Pick: cacheorphan. GitHub Actions caches are ref-scoped. A cache saved by a
pull_request run is scoped to refs/pull/N/merge and only reruns of that PR can
restore it. A cache saved on a feature or stack branch is invisible to sibling
branches and to main. Those orphan entries still count against the repo cache
quota (10 GB default, LRU eviction), so they can evict the default-branch
cache every PR actually reads. Workflows that only run on pull_request never
warm the default branch at all.

Evidence (primary, Dec 18-22 2026):
- Dec 19 2026, mrveiss/AutoBot-AI issue 23497: apt archive cache misses on
  every stack run; the exact key exists 3 times, 71 MB each, saved Dec 19
  22:10/22:52/23:46 UTC on refs/heads/stack/20261219-2347,
  stack/20261220-0047, stack/20261220-0142. Caches are branch-scoped; a run
  reads its own ref and the default branch only. Each run uploads another
  71 MB no later run can read. venv caches hit only because a main-ref entry
  from Dec 17 matched; next lockfile change saves from a stack ref and every
  later stack misses.
- Dec 21 2026, irsync-dev/irsync issue 1073: main cache set about 12.5 GB
  vs 10 GB limit; after a Cargo.lock change fresh main caches were evicted
  within the hour; 4 of 13 PR runs that day had jobs with no cache; musl
  check 35 min instead of about 20.
- Dec 21 2026, ardia-browser/ardia issue 12803: live audit 10.83 GB cache,
  above the 10 GB cliff, duplicate rotating prefixes, caches saved on PRs.
- GitHub docs (caching dependencies): runs restore caches from current
  branch or default branch; PR runs also base branch; cannot restore child
  or sibling branch caches; PR-created cache is scoped to the merge ref and
  only reruns of that PR can restore it; many PR caches can take most of the
  storage and trigger eviction.

Gap verified live Dec 22 2026: actionlint checks syntax/expressions, not
cache scope. zizmor cache-poisoning checks untrusted keys in release
workflows and cache-mode, not orphan scope or default-branch warming.
gh cache list shows entries after the fact and mostly hides the ref.
No static checker found that flags cache saves reachable only on refs
nobody else can restore. Name cacheorphan: no tool found with that name.

Tool: single-file stdlib Python CLI cacheorphan.py, offline, read-only,
deterministic sorted output, zero em dashes anywhere in repo.

Commands:
1. scan [path] [--default-branch main] [--json] [--quiet] [--strict]
   Scans .github/workflows/*.yml|yaml and .github/actions/*/action.yml|yaml
   under path (or path itself if it is a workflow file/dir).
   Indentation-based YAML subset parser, no third-party yaml.
   Extract per workflow: triggers (push branches/tags, pull_request,
   pull_request_target, schedule, workflow_dispatch, workflow_call),
   jobs with job-level if and cache-mode, steps with uses/if/with inputs.
   Cache-saving steps: actions/cache (not /restore), actions/cache/save,
   actions/setup-node|setup-python|setup-go|setup-java|setup-ruby with a
   cache: input that is not empty/false/none (setup-go caches by default,
   treat missing cache input on setup-go as saving; setup-node/python/java
   need explicit cache), Swatinem/rust-cache, actions/cache with
   lookup-only: true is NOT saving. cache-mode read/none at workflow or job
   level suppresses saving. Step or job if that gates to the default branch
   (github.ref == 'refs/heads/<default>', github.ref_name == '<default>',
   or event_name push/schedule combined with ref gate) counts as gated.
   Rules:
   - ORPHAN-PR-SAVE (high): saving step reachable on pull_request and not
     default-gated. Entry lands on refs/pull/N/merge.
   - ORPHAN-BRANCH-SAVE (medium): saving step reachable on push to
     non-default branches (push without branch filter, or branches list
     containing non-default or wildcards) and not default-gated.
   - NO-DEFAULT-WARM (high): workflow saves cache but no trigger can run
     it on the default branch (no push including default, no schedule,
     no workflow_dispatch), so the shared cache is never warmed by it.
     workflow_call counts as unknown, do not flag NO-DEFAULT-WARM then.
   - VOLATILE-KEY (high): key contains github.sha, github.run_id,
     github.run_number, github.run_attempt. New entry every run.
   - BRANCH-IN-KEY (medium): key contains github.ref, github.ref_name,
     github.head_ref, github.base_ref.
   - STATIC-KEY (medium): key has no ${{ }} expression at all; immutable
     entry can never be updated.
   - NO-RESTORE-KEYS (low): key uses hashFiles but no restore-keys.
   - COMPOSITE-UNKNOWN (low): saving step inside a composite action with
     no default gate; caller ref decides the scope.
   Verdict BLOCK if any high, WARN if any medium/low, else OK.
   Exit 0 ok/warn, 1 block or warn with --strict, 2 usage/no workflows.
2. audit <caches.json> [--default-branch main] [--quota-gb 10] [--json]
   Reads gh api /repos/O/R/actions/caches JSON (object with actions_caches
   list, or bare list). Each entry: key, ref, size_in_bytes,
   last_accessed_at. Classify refs: default (refs/heads/<default>),
   pull merge (refs/pull/*/merge), other branch, tag. Report counts and
   bytes per class, orphan bytes (pull merge plus other branch), quota
   percent, duplicate keys saved under multiple refs with wasted bytes
   (all copies beyond the default-branch one, or beyond the first).
   Exit 1 if orphan share over 50 percent of quota or total over quota.

Fixtures: fixtures/demo with workflows showing orphan PR save, volatile
key, gated save ok, setup-node cache, no-default-warm; fixtures/caches.json
sample export; fixtures/expected.txt byte-identical to demo scan output.
README with evidence, demo verbatim, rules, limits (YAML subset, expressions
not evaluated, reusable workflow callers not traced, matrix not expanded,
default branch assumed main unless flag). LICENSE MIT.
Tests: unittest, stdlib, temp dirs, at least 30 tests covering parser,
each rule, gating, cache-mode, setup actions, audit math, exit codes, json.
