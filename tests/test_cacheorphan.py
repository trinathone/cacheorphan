import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cacheorphan as co  # noqa: E402

FIXTURES = os.path.join(ROOT, "fixtures")
GIB = 1024 ** 3


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = co.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class TempRepo(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cacheorphan-test-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def write(self, rel, text):
        full = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(text)
        return full

    def workflow(self, text, name="wf.yml"):
        return self.write(os.path.join(".github", "workflows", name), text)

    def scan(self, text, default="main", name="wf.yml"):
        self.workflow(text, name)
        return co.run_scan(self.root, default)

    def rules(self, text, default="main"):
        return sorted(f["rule"] for f in self.scan(text, default)["findings"])


def wf(on, steps, extra="", job_extra=""):
    return "name: t\non:\n%s\n%sjobs:\n  j:\n    runs-on: ubuntu-latest\n%s    steps:\n%s\n" % (
        on, extra, job_extra, steps)


PR_ON = "  pull_request:"
PUSH_MAIN = "  push:\n    branches: [main]"
CACHE_STEP = (
    "      - uses: actions/cache@v4\n"
    "        with:\n"
    "          path: ~/.npm\n"
    "          key: npm-${{ hashFiles('**/package-lock.json') }}\n"
    "          restore-keys: npm-\n"
)


class ParserTests(unittest.TestCase):
    def test_block_map_and_seq(self):
        doc = co.parse_yaml("a: 1\nb:\n  - x\n  - y: 2\n    z: 3\n")
        self.assertEqual(doc["a"], "1")
        self.assertEqual(doc["b"][0], "x")
        self.assertEqual(doc["b"][1]["z"], "3")

    def test_seq_at_parent_indent(self):
        doc = co.parse_yaml("on:\n  schedule:\n  - cron: '0 1 * * *'\n")
        self.assertEqual(doc["on"]["schedule"][0]["cron"], "0 1 * * *")

    def test_flow_forms_and_comments(self):
        doc = co.parse_yaml("branches: [main, 'dev'] # note\nm: {a: 1, b: x}\n")
        self.assertEqual(list(doc["branches"]), ["main", "dev"])
        self.assertEqual(doc["m"]["b"], "x")

    def test_block_scalar_and_expression(self):
        doc = co.parse_yaml("k: |\n  one\n  two\nkey: ${{ a || b }}\n")
        self.assertEqual(doc["k"], "one\ntwo\n")
        self.assertEqual(doc["key"], "${{ a || b }}")

    def test_line_numbers(self):
        doc = co.parse_yaml("a: 1\nb:\n  - x\n  - y\n")
        self.assertEqual(doc.lines["b"], 2)
        self.assertEqual(doc["b"].lines, [3, 4])


class RuleTests(TempRepo):
    def test_orphan_pr_save(self):
        r = self.rules(wf(PR_ON + "\n" + PUSH_MAIN, CACHE_STEP))
        self.assertEqual(r, ["ORPHAN-PR-SAVE"])

    def test_orphan_branch_save_wildcard(self):
        on = "  push:\n    branches: ['**']"
        self.assertEqual(self.rules(wf(on, CACHE_STEP)), ["ORPHAN-BRANCH-SAVE"])

    def test_orphan_branch_save_push_without_filter(self):
        self.assertEqual(self.rules(wf("  push:", CACHE_STEP)), ["ORPHAN-BRANCH-SAVE"])

    def test_branches_block_list(self):
        on = "  push:\n    branches:\n      - main\n      - 'release/*'"
        self.assertEqual(self.rules(wf(on, CACHE_STEP)), ["ORPHAN-BRANCH-SAVE"])

    def test_branches_only_default_not_orphan(self):
        on = "  push:\n    branches:\n      - main"
        self.assertEqual(self.rules(wf(on, CACHE_STEP)), [])

    def test_no_default_warm_pr_only(self):
        step = ("      - uses: actions/setup-node@v4\n"
                "        with:\n          cache: npm\n")
        self.assertEqual(self.rules(wf(PR_ON, step)), ["NO-DEFAULT-WARM", "ORPHAN-PR-SAVE"])

    def test_no_default_warm_push_other_branch_only(self):
        on = "  push:\n    branches: [develop]"
        self.assertEqual(self.rules(wf(on, CACHE_STEP)), ["NO-DEFAULT-WARM", "ORPHAN-BRANCH-SAVE"])

    def test_workflow_dispatch_counts_as_warm(self):
        on = PR_ON + "\n  workflow_dispatch:"
        self.assertEqual(self.rules(wf(on, CACHE_STEP)), ["ORPHAN-PR-SAVE"])

    def test_workflow_call_not_flagged_no_default_warm(self):
        on = "  workflow_call:"
        self.assertEqual(self.rules(wf(on, CACHE_STEP)), [])

    def test_volatile_key(self):
        step = ("      - uses: actions/cache@v4\n        with:\n          path: p\n"
                "          key: b-${{ github.sha }}\n")
        r = self.scan(wf(PUSH_MAIN, step))
        self.assertEqual([f["rule"] for f in r["findings"]], ["VOLATILE-KEY"])
        self.assertEqual(r["findings"][0]["severity"], "high")
        self.assertEqual(r["verdict"], "BLOCK")

    def test_volatile_run_id(self):
        step = ("      - uses: actions/cache@v4\n        with:\n          path: p\n"
                "          key: b-${{ github.run_id }}-${{ github.run_attempt }}\n")
        self.assertIn("VOLATILE-KEY", self.rules(wf(PUSH_MAIN, step)))

    def test_branch_in_key(self):
        step = ("      - uses: actions/cache@v4\n        with:\n          path: p\n"
                "          key: b-${{ github.head_ref }}\n")
        r = self.rules(wf(PUSH_MAIN, step))
        self.assertEqual(r, ["BRANCH-IN-KEY"])

    def test_static_key(self):
        step = ("      - uses: actions/cache@v4\n        with:\n          path: p\n"
                "          key: fixed-key\n")
        self.assertEqual(self.rules(wf(PUSH_MAIN, step)), ["STATIC-KEY"])

    def test_no_restore_keys(self):
        step = ("      - uses: actions/cache@v4\n        with:\n          path: p\n"
                "          key: n-${{ hashFiles('lock') }}\n")
        r = self.scan(wf(PUSH_MAIN, step))
        self.assertEqual([f["rule"] for f in r["findings"]], ["NO-RESTORE-KEYS"])
        self.assertEqual(r["verdict"], "WARN")

    def test_restore_keys_present_clean(self):
        self.assertEqual(self.rules(wf(PUSH_MAIN, CACHE_STEP)), [])


class GatingTests(TempRepo):
    def gated_step(self, cond):
        return ("      - if: %s\n        uses: actions/cache@v4\n        with:\n"
                "          path: p\n          key: n-${{ hashFiles('l') }}\n"
                "          restore-keys: n-\n" % cond)

    def test_ref_form_gated(self):
        s = self.gated_step("github.ref == 'refs/heads/main'")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), [])

    def test_ref_name_form_gated(self):
        s = self.gated_step("${{ github.ref_name == 'main' }}")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), [])

    def test_gated_with_and(self):
        s = self.gated_step("github.event_name == 'push' && github.ref == 'refs/heads/main'")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), [])

    def test_job_level_gate(self):
        r = self.rules(wf(PR_ON + "\n" + PUSH_MAIN, CACHE_STEP,
                          job_extra="    if: github.ref == 'refs/heads/main'\n"))
        self.assertEqual(r, [])

    def test_wrong_branch_not_gated(self):
        s = self.gated_step("github.ref == 'refs/heads/develop'")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), ["ORPHAN-PR-SAVE"])

    def test_negated_gate_not_gated(self):
        s = self.gated_step("github.ref != 'refs/heads/main'")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), ["ORPHAN-PR-SAVE"])

    def test_or_with_ungated_side_not_gated(self):
        s = self.gated_step("github.ref == 'refs/heads/main' || github.event_name == 'pull_request'")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), ["ORPHAN-PR-SAVE"])

    def test_custom_default_branch(self):
        s = self.gated_step("github.ref == 'refs/heads/trunk'")
        self.assertEqual(self.rules(wf(PR_ON + "\n  push:\n    branches: [trunk]", s), "trunk"), [])
        self.assertEqual(self.rules(wf(PR_ON + "\n  push:\n    branches: [trunk]", s), "main"),
                         ["NO-DEFAULT-WARM", "ORPHAN-BRANCH-SAVE", "ORPHAN-PR-SAVE"])


class SavingStepTests(TempRepo):
    def test_cache_mode_read_workflow_level(self):
        r = self.rules(wf(PR_ON, CACHE_STEP, extra="cache-mode: read\n"))
        self.assertEqual(r, [])

    def test_cache_mode_none_job_level(self):
        r = self.rules(wf(PR_ON, CACHE_STEP, job_extra="    cache-mode: none\n"))
        self.assertEqual(r, [])

    def test_lookup_only_not_saving(self):
        s = ("      - uses: actions/cache@v4\n        with:\n          path: p\n"
             "          key: n-${{ hashFiles('l') }}\n          lookup-only: true\n")
        r = self.scan(wf(PR_ON, s))
        self.assertEqual(r["findings"], [])
        self.assertEqual(r["saving_steps"], 0)

    def test_setup_go_default_saves(self):
        s = "      - uses: actions/setup-go@v5\n        with:\n          go-version: '1.22'\n"
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), ["ORPHAN-PR-SAVE"])

    def test_setup_go_cache_false_not_saving(self):
        s = "      - uses: actions/setup-go@v5\n        with:\n          cache: false\n"
        self.assertEqual(self.rules(wf(PR_ON, s)), [])

    def test_setup_node_without_cache_not_saving(self):
        s = "      - uses: actions/setup-node@v4\n        with:\n          node-version: 20\n"
        r = self.scan(wf(PR_ON, s))
        self.assertEqual(r["findings"], [])
        self.assertEqual(r["saving_steps"], 0)

    def test_setup_node_cache_saves(self):
        s = "      - uses: actions/setup-node@v4\n        with:\n          cache: pnpm\n"
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), ["ORPHAN-PR-SAVE"])

    def test_restore_only_action_not_saving(self):
        s = ("      - uses: actions/cache/restore@v4\n        with:\n          path: p\n"
             "          key: fixed\n")
        r = self.scan(wf(PR_ON, s))
        self.assertEqual(r["findings"], [])
        self.assertEqual(r["saving_steps"], 0)

    def test_cache_save_action_saves(self):
        s = ("      - uses: actions/cache/save@v4\n        with:\n          path: p\n"
             "          key: n-${{ hashFiles('l') }}\n")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), ["ORPHAN-PR-SAVE"])

    def test_rust_cache_save_if_gated(self):
        s = ("      - uses: Swatinem/rust-cache@v2\n        with:\n"
             "          save-if: ${{ github.ref == 'refs/heads/main' }}\n")
        self.assertEqual(self.rules(wf(PR_ON + "\n" + PUSH_MAIN, s)), [])


class TriggerFormTests(TempRepo):
    def test_on_scalar(self):
        self.assertEqual(self.rules(wf("", CACHE_STEP).replace("on:\n\n", "on: pull_request\n")),
                         ["NO-DEFAULT-WARM", "ORPHAN-PR-SAVE"])

    def test_on_list(self):
        text = wf("", CACHE_STEP).replace("on:\n\n", "on: [push, pull_request]\n")
        self.assertEqual(self.rules(text), ["ORPHAN-BRANCH-SAVE", "ORPHAN-PR-SAVE"])

    def test_on_block_list(self):
        text = wf("  - pull_request\n  - schedule", CACHE_STEP)
        self.assertEqual(self.rules(text), ["ORPHAN-PR-SAVE"])


class CompositeTests(TempRepo):
    ACTION = ("name: setup\nruns:\n  using: composite\n  steps:\n"
              "    - uses: actions/cache@v4\n      with:\n        path: p\n"
              "        key: n-${{ hashFiles('l') }}\n        restore-keys: n-\n")

    def test_composite_unknown(self):
        self.write(".github/actions/setup/action.yml", self.ACTION)
        r = co.run_scan(self.root, "main")
        self.assertEqual([f["rule"] for f in r["findings"]], ["COMPOSITE-UNKNOWN"])
        self.assertEqual(r["composite_actions"], 1)
        self.assertEqual(r["verdict"], "WARN")

    def test_composite_gated_clean(self):
        gated = self.ACTION.replace("    - uses:", "    - if: github.ref == 'refs/heads/main'\n      uses:")
        self.write(".github/actions/setup/action.yml", gated)
        self.assertEqual(co.run_scan(self.root, "main")["findings"], [])


class ScanCommandTests(TempRepo):
    def test_exit_ok(self):
        self.workflow(wf(PUSH_MAIN, CACHE_STEP))
        code, out, _ = run_cli(["scan", self.root])
        self.assertEqual(code, 0)
        self.assertIn("verdict: OK", out)

    def test_exit_block(self):
        self.workflow(wf(PR_ON + "\n" + PUSH_MAIN, CACHE_STEP))
        code, out, _ = run_cli(["scan", self.root])
        self.assertEqual(code, 1)
        self.assertIn("ORPHAN-PR-SAVE", out)

    def test_warn_exit_and_strict(self):
        step = ("      - uses: actions/cache@v4\n        with:\n          path: p\n"
                "          key: fixed\n")
        self.workflow(wf(PUSH_MAIN, step))
        self.assertEqual(run_cli(["scan", self.root])[0], 0)
        self.assertEqual(run_cli(["scan", self.root, "--strict"])[0], 1)

    def test_no_workflows_exit_2(self):
        code, _, err = run_cli(["scan", self.root])
        self.assertEqual(code, 2)
        self.assertIn("no workflow files", err)

    def test_missing_path_exit_2(self):
        self.assertEqual(run_cli(["scan", os.path.join(self.root, "nope")])[0], 2)

    def test_quiet(self):
        self.workflow(wf(PR_ON + "\n" + PUSH_MAIN, CACHE_STEP))
        code, out, _ = run_cli(["scan", self.root, "--quiet"])
        self.assertEqual(out.strip(), "verdict: BLOCK (1 high, 0 medium, 0 low)")
        self.assertEqual(code, 1)

    def test_json_sorted_keys(self):
        self.workflow(wf(PR_ON, CACHE_STEP))
        code, out, _ = run_cli(["scan", self.root, "--json"])
        data = json.loads(out)
        self.assertEqual(out.strip(), json.dumps(data, indent=2, sort_keys=True))
        self.assertEqual(data["verdict"], "BLOCK")
        self.assertEqual(sorted(data["findings"][0]), list(data["findings"][0]))
        self.assertEqual(code, 1)

    def test_deterministic(self):
        self.workflow(wf(PR_ON, CACHE_STEP), "b.yml")
        self.workflow(wf(PR_ON, CACHE_STEP), "a.yml")
        first = run_cli(["scan", self.root])[1]
        self.assertEqual(first, run_cli(["scan", self.root])[1])
        self.assertLess(first.index("a.yml"), first.index("b.yml"))

    def test_single_file_path(self):
        full = self.workflow(wf(PR_ON, CACHE_STEP))
        self.assertEqual(run_cli(["scan", full])[0], 1)

    def test_unparseable_file_skipped(self):
        self.workflow("a: [unterminated\n", "bad.yml")
        self.workflow(wf(PUSH_MAIN, CACHE_STEP), "good.yml")
        r = co.run_scan(self.root, "main")
        self.assertEqual([s["path"] for s in r["skipped"]], [".github/workflows/bad.yml"])


class AuditTests(TempRepo):
    def caches(self, entries, wrap=True):
        data = {"total_count": len(entries), "actions_caches": entries} if wrap else entries
        return self.write("caches.json", json.dumps(data))

    @staticmethod
    def entry(key, ref, size):
        return {"key": key, "ref": ref, "size_in_bytes": size, "last_accessed_at": "2026-12-20T00:00:00Z"}

    def test_classify_ref(self):
        self.assertEqual(co.classify_ref("refs/heads/main", "main"), "default")
        self.assertEqual(co.classify_ref("refs/pull/9/merge", "main"), "pull_merge")
        self.assertEqual(co.classify_ref("refs/heads/stack/x", "main"), "other_branch")
        self.assertEqual(co.classify_ref("refs/tags/v1", "main"), "tag")
        self.assertEqual(co.classify_ref("weird", "main"), "unknown")
        self.assertEqual(co.classify_ref("refs/heads/main", "trunk"), "other_branch")

    def test_class_bytes_and_orphan(self):
        p = self.caches([
            self.entry("a", "refs/heads/main", 1 * GIB),
            self.entry("b", "refs/pull/1/merge", 2 * GIB),
            self.entry("c", "refs/heads/feat", 1 * GIB),
            self.entry("d", "refs/tags/v1", 1 * GIB),
        ])
        entries, _ = co.load_entries(p)
        r = co.run_audit(entries, "main", 10 * GIB)
        self.assertEqual(r["classes"]["default"]["bytes"], GIB)
        self.assertEqual(r["classes"]["pull_merge"]["count"], 1)
        self.assertEqual(r["orphan_bytes"], 3 * GIB)
        self.assertEqual(r["total_bytes"], 5 * GIB)
        self.assertEqual(r["orphan_percent_of_quota"], 30.0)
        self.assertEqual(r["flags"], [])

    def test_duplicate_wasted_bytes_keeps_default(self):
        p = self.caches([
            self.entry("k", "refs/heads/main", 1 * GIB),
            self.entry("k", "refs/pull/1/merge", 1 * GIB),
            self.entry("k", "refs/heads/feat", 2 * GIB),
            self.entry("solo", "refs/heads/main", GIB),
        ])
        entries, _ = co.load_entries(p)
        r = co.run_audit(entries, "main", 10 * GIB)
        self.assertEqual(len(r["duplicates"]), 1)
        d = r["duplicates"][0]
        self.assertEqual(d["copies"], 3)
        self.assertEqual(d["wasted_bytes"], 3 * GIB)
        self.assertEqual(d["kept_ref"], "refs/heads/main")

    def test_duplicate_same_ref_not_counted(self):
        p = self.caches([self.entry("k", "refs/heads/main", GIB), self.entry("k", "refs/heads/main", GIB)])
        entries, _ = co.load_entries(p)
        self.assertEqual(co.run_audit(entries, "main", 10 * GIB)["duplicates"], [])

    def test_duplicate_without_default_keeps_first_ref(self):
        p = self.caches([self.entry("k", "refs/pull/2/merge", GIB), self.entry("k", "refs/pull/1/merge", GIB)])
        entries, _ = co.load_entries(p)
        d = co.run_audit(entries, "main", 10 * GIB)["duplicates"][0]
        self.assertEqual(d["kept_ref"], "refs/pull/1/merge")
        self.assertEqual(d["wasted_bytes"], GIB)

    def test_exit_ok(self):
        p = self.caches([self.entry("a", "refs/heads/main", GIB)])
        code, out, _ = run_cli(["audit", p])
        self.assertEqual(code, 0)
        self.assertIn("status: OK", out)

    def test_exit_orphan_heavy(self):
        p = self.caches([self.entry("a", "refs/pull/1/merge", 6 * GIB)])
        code, out, _ = run_cli(["audit", p])
        self.assertEqual(code, 1)
        self.assertIn("ORPHAN-HEAVY", out)

    def test_orphan_exactly_half_not_flagged(self):
        p = self.caches([self.entry("a", "refs/pull/1/merge", 5 * GIB)])
        self.assertEqual(run_cli(["audit", p])[0], 0)

    def test_exit_over_quota(self):
        p = self.caches([self.entry("a", "refs/heads/main", 11 * GIB)])
        code, out, _ = run_cli(["audit", p, "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["flags"], ["OVER-QUOTA"])

    def test_quota_flag(self):
        p = self.caches([self.entry("a", "refs/heads/main", 3 * GIB)])
        self.assertEqual(run_cli(["audit", p, "--quota-gb", "2"])[0], 1)
        self.assertEqual(run_cli(["audit", p, "--quota-gb", "0"])[0], 2)

    def test_default_branch_flag(self):
        p = self.caches([self.entry("a", "refs/heads/trunk", 6 * GIB)])
        self.assertEqual(run_cli(["audit", p])[0], 1)
        self.assertEqual(run_cli(["audit", p, "--default-branch", "trunk"])[0], 0)

    def test_bare_list_accepted(self):
        p = self.caches([self.entry("a", "refs/heads/main", GIB)], wrap=False)
        self.assertEqual(run_cli(["audit", p])[0], 0)

    def test_bad_input_exit_2(self):
        bad = self.write("bad.json", "{not json")
        self.assertEqual(run_cli(["audit", bad])[0], 2)
        self.assertEqual(run_cli(["audit", os.path.join(self.root, "missing.json")])[0], 2)
        wrong = self.write("wrong.json", json.dumps({"hello": 1}))
        self.assertEqual(run_cli(["audit", wrong])[0], 2)

    def test_audit_json_sorted_keys(self):
        p = self.caches([self.entry("a", "refs/heads/main", GIB)])
        out = run_cli(["audit", p, "--json"])[1]
        self.assertEqual(out.strip(), json.dumps(json.loads(out), indent=2, sort_keys=True))


class FixtureTests(unittest.TestCase):
    def scan_fixture(self):
        return co.run_scan(os.path.join(FIXTURES, "demo"), "main")

    def rules_for(self, name):
        path = ".github/workflows/" + name
        return sorted(f["rule"] for f in self.scan_fixture()["findings"] if f["path"] == path)

    def test_ci(self):
        self.assertEqual(self.rules_for("ci.yml"), ["ORPHAN-PR-SAVE"])

    def test_pr_only(self):
        self.assertEqual(self.rules_for("pr-only.yml"), ["NO-DEFAULT-WARM", "ORPHAN-PR-SAVE"])

    def test_warm_clean(self):
        self.assertEqual(self.rules_for("warm.yml"), [])

    def test_volatile(self):
        self.assertEqual(self.rules_for("volatile.yml"),
                         ["BRANCH-IN-KEY", "ORPHAN-BRANCH-SAVE", "VOLATILE-KEY"])

    def test_demo_verdict_block(self):
        code, _, _ = run_cli(["scan", os.path.join(FIXTURES, "demo")])
        self.assertEqual(code, 1)

    def test_caches_fixture_audit(self):
        code, out, _ = run_cli(["audit", os.path.join(FIXTURES, "caches.json"), "--json"])
        data = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(data["flags"], ["ORPHAN-HEAVY"])
        self.assertEqual(data["classes"]["pull_merge"]["count"], 3)
        self.assertEqual(data["classes"]["other_branch"]["count"], 2)
        self.assertEqual(data["duplicate_wasted_bytes"], 2 * GIB)
        self.assertGreater(data["orphan_percent_of_quota"], 50)
        self.assertLess(data["total_percent_of_quota"], 100)

    def test_no_em_dash_in_repo(self):
        bad = []
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for n in files:
                p = os.path.join(base, n)
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    if "\u2014" in fh.read():
                        bad.append(p)
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
