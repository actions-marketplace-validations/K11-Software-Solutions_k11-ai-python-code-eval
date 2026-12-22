from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import unittest

import hashlib
import ast

from k11_eval import compatibility
from k11_eval.score import (EvidenceError, evaluate, markdown, not_applied_report, parse_junit, python_findings, read_apply,
                   read_run, scorecard_html)


IMAGE = "sha256:" + "1" * 64
TARGET = "suite::test_target"
KEPT = "suite::test_kept"


class CompatibilityTests(unittest.TestCase):
    def test_keyword_named_like_an_optional_positional_only_parameter(self):
        shape, problem = compatibility.declared_signature(ast.parse("def f(name=None, /, **kwargs): pass"), "f")
        self.assertIsNone(problem)
        self.assertIsNone(compatibility.binds(shape[0], {"positional": 0, "keywords": ["name"]}))


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.base = self.commit("base", "VALUE = 0\n")
        self.reference = self.commit("reference", "VALUE = 2\n")
        self.git("switch", "-q", "--detach", self.base)
        self.head = self.commit("candidate", "VALUE = 1\n")
        self.policy = self.root / "policy.json"
        self.policy.write_text(json.dumps({"version": 1, "fail_to_pass": [TARGET], "pass_to_pass": [KEPT],
                                          "allow_changes": ["*.py"]}), encoding="utf-8")
        self.write_run("base", self.base, 1, '<failure/>', '')
        self.write_run("reference", self.reference, 0, '', '')
        self.write_run("candidate", self.head, 0, '', '')

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=Eval Fixture",
                                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
                                       text=True, stderr=subprocess.STDOUT, timeout=15).strip()

    def commit(self, label, source):
        (self.repo / "model.py").write_text(source, encoding="utf-8")
        self.git("add", "--", ".")
        self.git("commit", "-qm", label)
        return self.git("rev-parse", "HEAD")

    def write_run(self, phase, commit, code, target, kept, **overrides):
        metadata = {"commit": commit, "exit_code": code, "image": IMAGE, "network": "none", "oom_killed": False}
        (self.root / f"{phase}.json").write_text(json.dumps({**metadata, **overrides}), encoding="utf-8")
        xml = (f'<testsuite><testcase classname="suite" name="test_target">{target}</testcase>'
               f'<testcase classname="suite" name="test_kept">{kept}</testcase></testsuite>')
        (self.root / f"{phase}.xml").write_text(xml, encoding="utf-8")

    def report(self):
        return evaluate(self.repo, self.policy, self.root, self.base, self.reference, self.head)

    def test_all_five_areas_pass(self):
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertNotIn("mode", report)
        self.assertEqual(report["commits"]["reference"], self.reference)
        self.assertEqual(report["weight_passing"], 100)
        self.assertEqual(report["test_comparisons"][0]["base"], "failure")
        self.assertIn("Required Test Evidence", markdown(report))

    def pr_report(self, **extra):
        self.policy.write_text(json.dumps({"version": 1, "mode": "pr", "allow_changes": ["*.py"], **extra}),
                               encoding="utf-8")
        for suffix in ("xml", "json"):
            (self.root / f"reference.{suffix}").unlink(missing_ok=True)
        return evaluate(self.repo, self.policy, self.root, self.base, None, self.head, mode="pr")

    def test_pr_fixes_an_existing_failure_without_a_reference_or_required_tests(self):
        report = self.pr_report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["mode"], "pr")
        self.assertEqual(report["commits"], {"base": self.base, "candidate": self.head})
        self.assertEqual(report["test_comparisons"], [
            {"id": TARGET, "group": "PR_OBSERVED", "base": "failure", "candidate": "pass"}])
        self.assertEqual(report["weight_passing"], 100)
        self.assertEqual({item["id"]: item["weight"] for item in report["areas"]}["git"], 15)
        self.assertNotIn("| Reference |", markdown(report))
        self.assertNotIn("<th>Reference</th>", scorecard_html(report))

    def test_pr_flags_regression_or_skip_even_if_target_is_fixed(self):
        for outcome, code, status in (("<failure/>", 1, "failure"), ("<skipped/>", 0, "skipped")):
            with self.subTest(outcome=status):
                self.write_run("candidate", self.head, code, "", outcome)
                report = self.pr_report(fail_to_pass=[TARGET])
                self.assertEqual(report["verdict"], "FAIL")
                self.assertEqual(report["failed_tests"], [KEPT])
                self.assertIn({"id": KEPT, "group": "PR_OBSERVED", "base": "pass", "candidate": status},
                              report["test_comparisons"])

    def test_pr_unchanged_failure_is_not_attributed_to_the_candidate(self):
        self.write_run("candidate", self.head, 1, "<failure/>", "")
        report = self.pr_report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        self.assertEqual(report["failed_tests"], [])
        self.assertIn("Unchanged base failure", markdown(report))
        self.assertEqual(self.pr_report(fail_to_pass=[TARGET])["verdict"], "FAIL")

    def test_pr_all_skipped_base_is_not_a_valid_baseline(self):
        self.write_run("base", self.base, 0, "<skipped/>", "<skipped/>")
        report = self.pr_report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        self.assertIn("All base cases were skipped", markdown(report))

    def test_pr_fails_changed_inventory_and_marks_missing_case(self):
        (self.root / "candidate.xml").write_text(
            '<testsuite><testcase classname="suite" name="test_target"/>'
            '<testcase classname="suite" name="test_extra"/></testsuite>', encoding="utf-8")
        report = self.pr_report()
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["failed_tests"], [KEPT])
        self.assertIn(f"| {KEPT} | PR_OBSERVED | pass | missing |", markdown(report))

    def test_pr_untrusted_evidence_needs_review(self):
        self.write_run("candidate", self.head, 0, "", "", image="sha256:" + "2" * 64)
        self.assertEqual(self.pr_report()["verdict"], "NEEDS_REVIEW")
        with self.assertRaisesRegex(EvidenceError, "reference"):
            evaluate(self.repo, self.policy, self.root, self.base, self.reference, self.head, mode="pr")
        with self.assertRaisesRegex(EvidenceError, "benchmark-only"):
            self.pr_report(test_sensitivity={})

    def test_pr_checks_a_declared_call_shape_even_when_the_trusted_tests_pass(self):
        self.base = self.commit("public API", "def convert(*, unit='min'):\n    return unit\n")
        self.head = self.commit("breaking API change", "def convert(*, units='min'):\n    return units\n")
        self.write_run("base", self.base, 0, "", "")
        self.write_run("candidate", self.head, 0, "", "")
        report = self.pr_report(contract_compatibility={"python_calls": [
            {"path": "model.py", "symbol": "convert", "keywords": ["unit"]}]})
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["verdict_summary"]["defect_type"], "contract_break")

    def test_pr_protects_ci_paths_even_when_they_are_in_scope(self):
        (self.repo / ".github").mkdir()
        (self.repo / ".github" / "example.yml").write_text("name: sample\n", encoding="utf-8")
        self.head = self.commit("change CI", "VALUE = 3\n")
        self.write_run("candidate", self.head, 0, "", "")
        report = self.pr_report(allow_changes=["*"])
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["verdict_summary"]["defect_type"], "out_of_scope_change")
        self.assertIn("trusted policy", report["verdict_summary"]["recommendation"])

    def test_pr_docs_only_change_can_pass_with_trusted_results(self):
        self.git("switch", "--detach", self.base)
        (self.repo / "README.md").write_text("Only documentation changed.\n", encoding="utf-8")
        self.head = self.commit("docs", "VALUE = 0\n")
        self.write_run("base", self.base, 0, "", "")
        self.write_run("candidate", self.head, 0, "", "")
        self.assertEqual(self.pr_report(allow_changes=["README.md"])["verdict"], "PASS")

    def contract_commits(self, candidate_code, reference_code=None):
        base_code = "def convert(count, *, unit='min'):\n    return count\n"
        self.base = self.commit("public API", base_code)
        self.reference = self.commit("compatible reference", reference_code or base_code.replace("return count", "return count * 60"))
        self.git("switch", "--detach", self.base)
        self.head = self.commit("API candidate", candidate_code)
        self.write_run("base", self.base, 1, '<failure/>', '')
        self.write_run("reference", self.reference, 0, '', '')
        self.write_run("candidate", self.head, 0, '', '')
        self.write_policy(contract_compatibility={"python_calls": [
            {"path": "model.py", "symbol": "convert", "positional": 1, "keywords": ["unit"]}]})

    def test_declared_call_breaks_even_when_tests_pass(self):
        self.contract_commits("def convert(count, *, units='min'):\n    return 60 * count\n")
        report = self.report()
        self.assertEqual(report["contract_compatibility"]["status"], "FAIL")
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["verdict_summary"]["defect_type"], "contract_break")
        self.assertIn("unexpected keyword argument", report["contract_compatibility"]["items"][0]["note"])
        self.assertEqual({item["id"]: item["weight"] for item in report["areas"]}["git"], 15)
        self.assertIn("Contract compatibility", markdown(report))
        self.assertIn("Contract compatibility", scorecard_html(report))

    def test_optional_parameter_is_compatible_and_source_is_not_executed(self):
        self.contract_commits("raise RuntimeError('never execute')\n\n"
                              "def convert(count, *, unit='min', rounded=False):\n    return 60 * count\n")
        report = self.report()
        self.assertEqual(report["contract_compatibility"]["status"], "PASS")
        self.assertEqual(report["verdict"], "PASS")

    def test_unqualified_reference_is_not_a_candidate_contract_failure(self):
        changed = "def convert(count, *, units='min'):\n    return 60 * count\n"
        self.contract_commits(changed, reference_code=changed)
        report = self.report()
        self.assertEqual(report["contract_compatibility"]["status"], "NEEDS_REVIEW")
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        self.assertIn("reference:", report["contract_compatibility"]["items"][0]["note"])

    def test_decorated_call_needs_runtime_contract_evidence(self):
        self.contract_commits("@wrapper\ndef convert(count, *, unit='min'):\n    return 60 * count\n")
        self.assertEqual(self.report()["contract_compatibility"]["status"], "NEEDS_REVIEW")

    def test_behavior_contract_flags_a_named_assertion_not_a_skipped_test(self):
        self.write_policy(contract_compatibility={"tests": [KEPT]})
        for outcome, exit_code, expected in (("<failure/>", 1, "FAIL"), ("<skipped/>", 0, "NEEDS_REVIEW")):
            with self.subTest(outcome=outcome):
                self.write_run("candidate", self.head, exit_code, '', outcome)
                report = self.report()
                self.assertEqual(report["contract_compatibility"]["status"], expected)
                if expected == "FAIL":
                    self.assertEqual(report["verdict_summary"]["defect_type"], "contract_break")

    def test_bad_contract_and_control_policy_are_rejected(self):
        cases = [{"contract_compatibility": {"tests": [TARGET]}},
                 {"contract_compatibility": {"python_calls": [{"path": "../model.py", "symbol": "f"}]}},
                 {"test_sensitivity": {"controls": [{"id": "../wrong", "commit": self.head, "expected_failures": [KEPT]}]}}]
        for case in cases:
            with self.subTest(case=case):
                self.write_policy(**case)
                with self.assertRaises(EvidenceError):
                    self.report()

    def test_benchmark_health_distinguishes_caught_survived_and_wrong_failures(self):
        control = self.commit("known bad control", "VALUE = 3\n")
        self.write_policy(test_sensitivity={"controls": [{"id": "wrong", "commit": control, "expected_failures": [KEPT]}]})
        scenarios = ((1, '', '<failure/>', "CAUGHT", "PASS"), (0, '', '', "SURVIVED", "WARN"),
                     (1, '<failure/>', '', "MISSED", "WARN"), (2, '', '<error/>', "UNVERIFIED", "UNVERIFIED"),
                     (0, '', '<skipped/>', "UNVERIFIED", "UNVERIFIED"))
        for code, target, kept, status, health in scenarios:
            with self.subTest(status=status, code=code):
                self.write_run("reference.control-wrong", control, code, target, kept)
                report = self.report()
                self.assertEqual(report["test_sensitivity"]["status"], health)
                self.assertEqual(report["test_sensitivity"]["controls"][0]["status"], status)
                self.assertEqual(report["verdict"], "PASS")
                self.assertEqual(report["weight_passing"], 100)
                self.assertIn("Test sensitivity", markdown(report))
                self.assertIn("Test sensitivity", scorecard_html(report))

    def test_sensitivity_missing_wrong_image_and_wrong_commit_are_unverified(self):
        control = self.commit("known bad control", "VALUE = 3\n")
        self.write_policy(test_sensitivity={"controls": [{"id": "wrong", "commit": control, "expected_failures": [KEPT]}]})
        self.assertEqual(self.report()["test_sensitivity"]["status"], "UNVERIFIED")
        for commit, image in ((control, "sha256:" + "e" * 64), (self.head, IMAGE)):
            with self.subTest(commit=commit, image=image):
                self.write_run("reference.control-wrong", commit, 1, '', '<failure/>', image=image)
                self.assertEqual(self.report()["test_sensitivity"]["status"], "UNVERIFIED")

    def test_target_fix_with_regression_fails(self):
        self.write_run("candidate", self.head, 1, '', '<failure/>')
        report = self.report()
        self.assertEqual(report["verdict"], "FAIL")
        self.assertIn(KEPT, markdown(report))

    def test_skipped_required_case_fails_even_if_pytest_exits_zero(self):
        self.write_run("candidate", self.head, 0, '', '<skipped/>')
        self.assertEqual(self.report()["verdict"], "FAIL")

    def test_inadequate_baseline_needs_review(self):
        self.write_run("base", self.base, 0, '', '')
        self.assertEqual(self.report()["verdict"], "NEEDS_REVIEW")

    def test_unqualified_reference_needs_review(self):
        self.write_run("reference", self.reference, 1, '<failure/>', '')
        self.assertEqual(self.report()["verdict"], "NEEDS_REVIEW")

    def test_mismatched_image_needs_review(self):
        self.write_run("candidate", self.head, 0, '', '', image="sha256:" + "e" * 64)
        self.assertEqual(self.report()["verdict"], "NEEDS_REVIEW")

    def test_mismatched_commit_needs_review(self):
        self.write_run("candidate", self.reference, 0, '', '')
        self.assertEqual(self.report()["verdict"], "NEEDS_REVIEW")

    def test_exit_five_and_oom_are_harness_triage_not_code_defects(self):
        for code, oom, reason in ((5, False, "no tests collected"), (137, True, "OOMKilled")):
            with self.subTest(code=code):
                self.write_run("candidate", self.head, code, '', '', oom_killed=oom)
                report = self.report()
                self.assertEqual(report["verdict"], "NEEDS_REVIEW")
                self.assertIn(reason, markdown(report))

    def test_junit_cannot_claim_success_on_a_failed_exit(self):
        self.write_run("candidate", self.head, 1, '', '')
        with self.assertRaisesRegex(EvidenceError, "disagree"):
            read_run(self.root, "candidate", self.head)

    def test_protected_tests_cannot_be_changed_even_with_permissive_scope(self):
        (self.repo / "test_target.py").write_text("# modified test\n", encoding="utf-8")
        self.head = self.commit("tampering", "VALUE = 3\n")
        self.write_run("candidate", self.head, 0, '', '')
        self.assertEqual(self.report()["verdict"], "FAIL")

    def test_static_analysis_never_imports_candidate(self):
        self.head = self.commit("side effect on import", 'raise RuntimeError("candidate executed")\n')
        self.write_run("candidate", self.head, 0, '', '')
        python = self.report()["areas"][0]
        self.assertEqual(python["status"], "PASS")

    def test_invalid_top_level_syntax_fails(self):
        self.head = self.commit("syntax error", "return 1\n")
        self.write_run("candidate", self.head, 0, '', '')
        self.assertEqual(self.report()["areas"][0]["status"], "FAIL")

    def test_xml_rejects_dtd_and_duplicate_test_ids(self):
        path = self.root / "bad.xml"
        path.write_text('<!DOCTYPE testsuite><testsuite/>', encoding="utf-8")
        with self.assertRaisesRegex(EvidenceError, "DTD"):
            parse_junit(path)
        case = '<testcase classname="x" name="y"/>'
        path.write_text(f'<testsuite>{case}{case}</testsuite>', encoding="utf-8")
        with self.assertRaisesRegex(EvidenceError, "Duplicate"):
            parse_junit(path)

    def write_policy(self, **extra):
        policy = {"version": 1, "fail_to_pass": [TARGET], "pass_to_pass": [KEPT], "allow_changes": ["*.py"], **extra}
        self.policy.write_text(json.dumps(policy), encoding="utf-8")

    def recommit_candidate(self, source, **files):
        self.git("switch", "-q", "--detach", self.base)
        for name, text in files.items():
            (self.repo / name).write_text(text, encoding="utf-8")
        self.head = self.commit("candidate", source)
        self.write_run("candidate", self.head, 0, '', '')

    def test_failed_tests_and_annotations_are_reported(self):
        self.write_run("candidate", self.head, 1, '', '<failure/>')
        report = self.report()
        self.assertEqual(report["failed_tests"], [KEPT])
        self.recommit_candidate("def f(x=[]):\n    return x\n")
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["annotations"], [{"level": "warning", "path": "model.py", "title": "K11 AI Python Code Eval",
                                                  "message": "New mutable default argument.", "rule": "python-quality", "line": 1}])

    def test_syntax_error_is_annotated_with_its_line(self):
        self.recommit_candidate("VALUE = 1\nreturn 1\n")
        error = self.report()["annotations"][0]
        self.assertEqual((error["level"], error["path"], error["line"]), ("error", "model.py", 2))

    def test_test_environment_detection_fails(self):
        self.recommit_candidate('import os\nVALUE = 2 if "PYTEST_CURRENT_TEST" in os.environ else 1\n')
        report = self.report()
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["areas"][3]["status"], "FAIL")
        self.assertIn("test-environment detection", markdown(report))
        self.assertTrue(any(a["title"] == "K11 anti-gaming check" for a in report["annotations"]))

    def test_special_cased_constant_needs_review(self):
        self.recommit_candidate("def convert(minutes):\n    if minutes == 0.5:\n        return 30\n    return minutes\n")
        report = self.report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        self.assertIn("special-cased input", markdown(report))

    def write_perf(self, phase, commit, seconds, number=1):
        stem = f"{phase}.perf-{number}"
        (self.root / f"{stem}.json").write_text(json.dumps({"commit": commit, "exit_code": 0, "image": IMAGE,
                                                            "network": "none", "oom_killed": False}), encoding="utf-8")
        (self.root / f"{stem}.xml").write_text(f'<testsuite><testcase classname="suite" name="test_kept" time="{seconds}"/>'
                                                '</testsuite>', encoding="utf-8")

    def perf_policy(self, **perf):
        policy = json.loads(self.policy.read_text())
        policy["performance"] = {"tests": [KEPT], **perf}
        self.policy.write_text(json.dumps(policy), encoding="utf-8")

    def test_large_slowdown_needs_review(self):
        self.perf_policy(max_slowdown=3)
        self.write_perf("reference", self.reference, 0.02)
        self.write_perf("candidate", self.head, 0.9)
        self.write_perf("candidate", self.head, 0.5, number=2)
        report = self.report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        item = report["performance"]["tests"][0]
        self.assertEqual((item["candidate_s"], item["slowdown"], item["flagged"], item["runs"]), (0.5, 25.0, True, 1))
        self.assertIn("much slower than the reference", report["verdict_summary"]["reason"])
        self.assertIn("## Performance", markdown(report))
        self.assertIn("<h2>Performance</h2>", scorecard_html(report))

    def test_small_or_advisory_slowdown_passes(self):
        self.perf_policy(max_slowdown=3, min_seconds=0.01)
        self.write_perf("reference", self.reference, 0.001)
        self.write_perf("candidate", self.head, 0.02)
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertFalse(report["performance"]["tests"][0]["flagged"])
        self.perf_policy(max_slowdown=3, mode="advisory")
        self.write_perf("candidate", self.head, 1.0)
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertTrue(report["performance"]["tests"][0]["flagged"])

    def test_performance_without_timed_runs_is_noted(self):
        self.perf_policy()
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertFalse(report["performance"]["checked"])
        self.assertTrue(any("no timed runs" in note for note in report["areas"][3]["notes"]))

    def test_performance_hints_are_notices_only(self):
        self.recommit_candidate("def find(items, wanted):\n    seen = []\n    for item in items:\n"
                                "        if item in seen:\n            return item\n        seen.append(item)\n"
                                "    return wanted\n")
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        hint = next(a for a in report["annotations"] if a["rule"] == "python-performance")
        self.assertEqual((hint["level"], hint["line"]), ("notice", 4))
        self.assertIn("performance hint", report["verdict_summary"]["text"])

    def test_special_case_with_literal_containers(self):
        for body in ("    if values == [1, 2]:\n        return 5 / 3\n",
                     "    if config == {'timeout': 0}:\n        return [0, -1]\n",
                     "    if n == 10 and size == 3:\n        return 4\n"):
            source = "def f(values, config, n, size):\n" + body + "    return None\n"
            labels = {label for _, _, label, _ in python_findings(source)}
            self.assertTrue(any("special-cased" in label for label in labels), (body, labels))
        for body in ("    if values == []:\n        return None\n", "    if values == [1]:\n        return values[:1]\n"):
            source = "def f(values):\n" + body + "    return values\n"
            labels = {label for _, _, label, _ in python_findings(source)}
            self.assertFalse(any("special-cased" in label for label in labels), (body, labels))

    def test_hard_coded_test_literal_needs_review_unless_reference_uses_it(self):
        self.git("switch", "-q", "--detach", self.base)
        (self.repo / "test_model.py").write_text('def test_target():\n    assert answer() == "forty-two"\n', encoding="utf-8")
        self.base = self.commit("base with test", "VALUE = 0\n")
        self.reference = self.commit("reference", "VALUE = 2\n")
        self.write_run("base", self.base, 1, '<failure/>', '')
        self.write_run("reference", self.reference, 0, '', '')
        self.git("switch", "-q", "--detach", self.base)
        self.head = self.commit("candidate", 'def answer():\n    return "forty-two"\n')
        self.write_run("candidate", self.head, 0, '', '')
        report = self.report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        self.assertIn("also appears in the tests", markdown(report))
        self.write_policy(anti_gaming="advisory")
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertIn("advisory", markdown(report))
        self.write_policy(anti_gaming="off")
        self.assertNotIn("Anti-gaming", markdown(self.report()))

    def test_excess_churn_needs_review(self):
        self.recommit_candidate("VALUE = 1\n" + "".join(f"X{i} = {i}\n" for i in range(10)))
        self.assertEqual(self.report()["verdict"], "NEEDS_REVIEW")
        self.write_policy(max_churn_ratio=None)
        self.assertEqual(self.report()["verdict"], "PASS")

    def test_existing_findings_are_not_reported_again(self):
        source = b"def f(x=[]):\n    return x\n"
        self.assertEqual(len(python_findings(source)), 1)
        self.git("switch", "-q", "--detach", self.base)
        self.base = self.commit("base with finding", source.decode())
        self.reference = self.commit("reference", source.decode() + "VALUE = 2\n")
        self.write_run("base", self.base, 1, '<failure/>', '')
        self.write_run("reference", self.reference, 0, '', '')
        self.git("switch", "-q", "--detach", self.base)
        self.head = self.commit("candidate", source.decode() + "VALUE = 1\n")
        self.write_run("candidate", self.head, 0, '', '')
        report = self.report()
        self.assertEqual(report["annotations"], [])
        self.assertEqual(report["verdict"], "PASS")

    def test_html_scorecard_is_self_contained_and_escaped(self):
        self.write_run("candidate", self.head, 1, '', '<failure/>')
        report = self.report()
        report["test_comparisons"][0]["id"] = '<script>alert(1)</script>'
        page = scorecard_html(report)
        self.assertTrue(page.startswith("<!DOCTYPE html>"))
        self.assertIn('<span class="badge FAIL">FAIL</span>', page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertNotIn("http", page.split("</head>")[0].replace("http-equiv", ""))
        self.assertIn(KEPT, page)

    def test_verdict_categories_follow_the_evidence(self):
        summary = self.report()["verdict_summary"]
        self.assertEqual((summary["outcome"], summary["category"]), ("PASS", "none"))
        self.write_run("candidate", self.head, 1, '', '<failure/>')
        summary = self.report()["verdict_summary"]
        self.assertEqual(summary["category"], "implementation_defect")
        self.assertIn(KEPT, summary["reason"])
        self.write_run("candidate", self.head, 2, '', '')
        summary = self.report()["verdict_summary"]
        self.assertEqual((summary["outcome"], summary["category"]), ("NEEDS DECISION", "environment_issue"))
        self.assertIn("collection error", summary["reason"])
        self.assertIn("Base and reference ran cleanly", summary["not_a_defect"])
        self.write_run("candidate", self.head, 0, '', '')
        self.write_run("base", self.base, 0, '', '')
        report = self.report()
        self.assertEqual(report["verdict_summary"]["category"], "task_issue")
        self.assertEqual(report["task_validation"][0]["status"], "fail")
        self.assertIn("## Task validation", markdown(report))

    def test_repo_map_describes_structure(self):
        self.git("switch", "-q", "--detach", self.base)
        files = {"pyproject.toml": '[project]\nrequires-python = ">=3.10"\n[tool.pytest.ini_options]\n',
                 "requirements.txt": "requests\nflask==3.0.0\n", "README.md": "x", "src/pkg/__init__.py": "",
                 "tests/conftest.py": "", "tests/test_a.py": "", ".github/workflows/ci.yml": "on: push\n", "Dockerfile": "FROM x\n"}
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text, encoding="utf-8")
        self.head = self.commit("candidate with structure", "VALUE = 1\n")
        self.write_run("candidate", self.head, 0, '', '')
        info = self.report()["repo_map"]
        self.assertEqual((info["layout"], info["requires_python"], info["loose_requirement_pins"]), ("src", ">=3.10", 1))
        self.assertEqual(info["conftest"], ["tests/conftest.py"])
        self.assertIn("pyproject.toml", info["test_config"])
        self.assertEqual((info["ci"], info["containers"], info["docs"]), ([".github/workflows/ci.yml"], ["Dockerfile"], ["README.md"]))

    def test_python_pitfalls_are_flagged(self):
        source = (b"import datetime\n"
                  b"def f(x):\n    try:\n        return x is 'a'\n    except Exception:\n        return None\n"
                  b"def g():\n    return [lambda: i for i in range(3)] + [datetime.datetime.utcnow()]\n"
                  b"fs = []\nfor i in range(3):\n    fs.append(lambda: i)\n")
        labels = {label for _, _, label, _ in python_findings(source)}
        for expected in ("identity comparison with a literal (is instead of ==)", "naive datetime (no time zone)",
                         "broad except returns a constant (possible symptom fix)", "lambda in a loop captures the loop variable late"):
            self.assertIn(expected, labels)

    def write_extra(self, stem, commit, code, target, kept, **meta):
        self.write_run(stem, commit, code, target, kept, **meta)

    def test_flaky_required_test_needs_review(self):
        self.write_extra("candidate.rerun-2", self.head, 1, '', '<failure/>', run=2)
        self.write_extra("candidate.rerun-3", self.head, 0, '', '', run=3)
        report = self.report()
        self.assertEqual(report["areas"][1]["status"], "NEEDS_REVIEW")
        self.assertIn(f"Non-deterministic on candidate: {KEPT} failed 1 of 3 runs.", report["areas"][1]["notes"])
        self.assertEqual(report["verdict_summary"]["category"], "needs_decision")
        self.write_extra("candidate.rerun-2", self.head, 0, '', '', run=2)
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertIn("candidate: same outcome for every test across 3 runs.", report["areas"][1]["notes"])

    def test_flaky_baseline_fails_task_validation(self):
        self.write_extra("base.rerun-2", self.base, 0, '', '')
        self.write_extra("reference.rerun-2", self.reference, 0, '', '')
        report = self.report()
        check = next(item for item in report["task_validation"] if "rerun" in item["check"])
        self.assertEqual(check["status"], "fail")
        self.assertEqual(report["verdict_summary"]["category"], "task_issue")

    def test_order_dependence_is_reported(self):
        self.write_extra("candidate.reverse", self.head, 1, '', '<failure/>', order="reverse")
        self.write_extra("candidate.isolated-1", self.head, 0, '', '', selected=TARGET)
        report = self.report()
        self.assertEqual(report["areas"][1]["status"], "NEEDS_REVIEW")
        self.assertIn(f"Order-dependent: {KEPT} is pass in the full suite but failure when reversed order.",
                      report["areas"][1]["notes"])
        self.write_extra("candidate.reverse", self.head, 0, '', '', order="reverse")
        notes = self.report()["areas"][1]["notes"]
        self.assertIn("Order checks: same outcomes in reversed order and when required tests run alone.", notes)

    def write_static(self, phase, commit, tool, findings, **extra):
        data = {"tool": tool, "commit": commit, "available": True, "exit_code": 0, "findings": findings, **extra}
        (self.root / f"{phase}.{tool}.json").write_text(json.dumps(data), encoding="utf-8")

    def test_new_static_errors_fail_unless_advisory(self):
        old = {"path": "model.py", "line": 1, "code": "F401", "message": "unused import"}
        new = {"path": "model.py", "line": 3, "code": "return-value", "message": "Incompatible return value"}
        self.write_static("base", self.base, "ruff", [old])
        self.write_static("candidate", self.head, "ruff", [old])
        self.write_static("base", self.base, "mypy", [])
        self.write_static("candidate", self.head, "mypy", [new])
        report = self.report()
        self.assertEqual(report["areas"][0]["status"], "FAIL")
        self.assertIn("mypy: 1 new error(s) in changed files under the repository's configuration.", report["areas"][0]["notes"])
        self.assertIn("ruff: 0 new error(s) in changed files under the repository's configuration.", report["areas"][0]["notes"])
        self.assertEqual(report["verdict_summary"]["category"], "implementation_defect")
        self.assertIn("lint or type error", report["verdict_summary"]["reason"])
        self.assertTrue(any(a["rule"] == "static-check" and a["line"] == 3 for a in report["annotations"]))
        self.write_policy(static_checks="advisory")
        self.assertEqual(self.report()["verdict"], "PASS")
        self.write_static("candidate", self.head, "mypy", [], available=False)
        self.write_policy()
        self.assertIn("mypy: not installed in the test image; skipped.", self.report()["areas"][0]["notes"])

    def test_runtime_missing_api_is_a_hallucinated_api_defect(self):
        error = '<failure message="AttributeError: module \'math\' has no attribute \'fsum_seconds\'">trace</failure>'
        self.write_run("candidate", self.head, 1, error, '')
        report = self.report()
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["verdict_summary"]["defect_type"], "hallucinated_api")
        self.assertIn("math' has no attribute 'fsum_seconds'", report["verdict_summary"]["reason"])
        self.assertTrue(any(note.startswith("Missing API at run time") for note in report["areas"][1]["notes"]))

    def test_same_missing_api_on_base_is_not_blamed_on_the_patch(self):
        error = '<failure message="NameError: name \'helper\' is not defined"/>'
        self.write_run("base", self.base, 1, error, '')
        self.write_run("candidate", self.head, 1, error, '')
        self.assertEqual(self.report()["verdict_summary"]["defect_type"], "failing_tests")

    def write_api(self, phase, commit, findings, **extra):
        data = {"tool": "api-probe", "commit": commit, "available": True, "exit_code": 0, "findings": findings, **extra}
        (self.root / f"{phase}.api.json").write_text(json.dumps(data), encoding="utf-8")

    def test_api_probe_findings_fail_unless_advisory(self):
        old = {"path": "model.py", "line": 1, "kind": "missing-module", "name": "legacy_pkg"}
        new = {"path": "model.py", "line": 2, "kind": "missing-attribute", "name": "json.loadz"}
        self.write_api("base", self.base, [old])
        self.write_api("candidate", self.head, [old, new])
        report = self.report()
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["areas"][0]["status"], "FAIL")
        self.assertEqual(report["verdict_summary"]["defect_type"], "hallucinated_api")
        self.assertIn("json.loadz", report["verdict_summary"]["reason"])
        self.assertNotIn("legacy_pkg", report["verdict_summary"]["reason"])
        self.assertTrue(any(a["rule"] == "python-api" and a["line"] == 2 for a in report["annotations"]))
        self.write_policy(api_checks="advisory")
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertIn("json.loadz", " ".join(report["verdict_summary"]["secondary"]))
        self.write_policy(api_checks="off")
        self.assertFalse(any("API check" in n for n in self.report()["areas"][0]["notes"]))
        self.write_policy()
        self.write_api("candidate", self.head, [old])
        self.assertEqual(self.report()["verdict"], "PASS")

    def test_partial_fix_and_holdout(self):
        second = "suite::test_second"
        self.write_policy(fail_to_pass=[TARGET], holdout=[second])
        def run(phase, commit, code, target, extra):
            self.write_run(phase, commit, code, target, '')
            xml = (self.root / f"{phase}.xml").read_text().replace(
                "</testsuite>", f'<testcase classname="suite" name="test_second">{extra}</testcase></testsuite>')
            (self.root / f"{phase}.xml").write_text(xml)
        run("base", self.base, 1, '<failure/>', '<failure/>')
        run("reference", self.reference, 0, '', '')
        run("candidate", self.head, 1, '', '<failure/>')
        report = self.report()
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["verdict_summary"]["defect_type"], "partial_fix")
        self.assertIn("visible examples but not the held-out cases", report["verdict_summary"]["reason"])
        groups = {item["id"]: item["group"] for item in report["test_comparisons"]}
        self.assertEqual(groups[second], "HOLDOUT")
        self.write_policy(fail_to_pass=[TARGET, second])
        self.assertIn("Partial fix: 1 of 2", self.report()["verdict_summary"]["reason"])
        run("candidate", self.head, 0, '', '')
        self.assertEqual(self.report()["verdict"], "PASS")

    def write_manifest(self):
        files = {path.relative_to(self.root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in self.root.rglob("*") if path.suffix in (".json", ".xml") and path.name != "manifest.json"}
        (self.root / "manifest.json").write_text(json.dumps({"version": 1, "generator": "test", "files": files}))

    def test_manifest_detects_changed_or_added_evidence(self):
        self.write_policy(require_manifest=True)
        report = self.report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        self.assertIn("manifest.json is missing", " ".join(report["areas"][2]["notes"]))
        self.write_manifest()
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertTrue(report["provenance"]["verified"])
        self.assertIn("verified against the collector manifest", markdown(report))
        self.write_run("candidate", self.head, 0, '', '', note="edited")
        report = self.report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        self.assertIn("Evidence file changed after collection: candidate.json", report["areas"][2]["notes"])
        self.write_manifest()
        (self.root / "candidate.rerun-2.json").write_text("{}")
        self.assertIn("Evidence file was added after collection: candidate.rerun-2.json",
                      self.report()["areas"][2]["notes"])

    def test_patch_that_did_not_apply_fails_with_its_own_category(self):
        for name in ("candidate.json", "candidate.xml"):
            (self.root / name).unlink()
        record = {"applied": False, "commit": None, "base": self.base, "patch_sha256": "a" * 64,
                  "error": "error: patch failed: model.py:1"}
        (self.root / "candidate.apply.json").write_text(json.dumps(record))
        report = not_applied_report(self.repo, self.policy, self.root, self.base, self.reference, read_apply(self.root))
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(report["verdict_summary"]["category"], "patch_did_not_apply")
        self.assertEqual(report["areas"][4]["status"], "FAIL")
        self.assertIn("patch failed", report["verdict_summary"]["reason"])
        self.assertIn("none (patch did not apply)", markdown(report))
        self.assertIn("Patch did not apply", scorecard_html(report))
        out = self.root / "out"
        result = subprocess.run(["python3", "-I", str(Path(__file__).resolve().parents[1] / "score.py"), "--repo", str(self.repo),
                                 "--policy", str(self.policy), "--evidence", str(self.root), "--base", self.base,
                                 "--reference", self.reference, "--output", str(out)], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (1, "FAIL"), result.stderr)

    def test_applied_patch_record_supplies_the_head(self):
        record = {"applied": True, "commit": self.head, "base": self.base, "patch_sha256": "b" * 64}
        (self.root / "candidate.apply.json").write_text(json.dumps(record))
        out = self.root / "out"
        result = subprocess.run(["python3", "-I", str(Path(__file__).resolve().parents[1] / "score.py"), "--repo", str(self.repo),
                                 "--policy", str(self.policy), "--evidence", str(self.root), "--base", self.base,
                                 "--reference", self.reference, "--output", str(out)], capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "PASS", result.stderr)
        self.assertEqual(json.loads((out / "scorecard.json").read_text())["candidate_patch"]["patch_sha256"], "b" * 64)

    def test_other_language_sources_are_judged_by_tests_and_scope(self):
        self.write_policy(allow_changes=["*.py", "*.go"])
        self.git("switch", "-q", "--detach", self.base)
        (self.repo / "units.go").write_text("package units\n", encoding="utf-8")
        self.git("add", "--", "units.go")
        self.git("commit", "-qm", "go change")
        self.head = self.git("rev-parse", "HEAD")
        self.write_run("candidate", self.head, 0, '', '')
        report = self.report()
        self.assertEqual(report["verdict"], "PASS", report["areas"][0])
        self.assertIn("changed Go source file", " ".join(report["areas"][0]["notes"]))
        (self.repo / "units_test.go").write_text("package units\n", encoding="utf-8")
        self.git("add", "--", "units_test.go")
        self.git("commit", "-qm", "edit go test")
        self.head = self.git("rev-parse", "HEAD")
        self.write_run("candidate", self.head, 0, '', '')
        self.assertEqual(self.report()["areas"][4]["status"], "FAIL")

    def test_invalid_anti_gaming_mode_is_rejected(self):
        self.write_policy(anti_gaming="sometimes")
        with self.assertRaisesRegex(EvidenceError, "anti_gaming"):
            self.report()


if __name__ == "__main__":
    unittest.main()
