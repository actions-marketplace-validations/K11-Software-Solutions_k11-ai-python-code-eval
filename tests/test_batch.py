from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import unittest

from k11_eval.batch import EvidenceError, evaluate_batch, leaderboard_html, markdown, pass_at_k, read_manifest, stage


IMAGE = "sha256:" + "1" * 64


class BatchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.base = self.commit("VALUE = 0\n")
        self.reference = self.commit("VALUE = 2\n")
        self.policy = self.root / "policy.json"
        self.policy.write_text(json.dumps({"version": 1, "fail_to_pass": ["s::t"], "pass_to_pass": ["s::k"],
                                           "allow_changes": ["*.py"]}), encoding="utf-8")
        self.evidence = self.root / "evidence"
        self.write_run(self.evidence, "base", self.base, 1, "<failure/>", "")
        self.write_run(self.evidence, "reference", self.reference, 0, "", "")
        self.candidates = []

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                        "-c", "commit.gpgsign=false", *args], text=True).strip()

    def commit(self, source):
        (self.repo / "model.py").write_text(source, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "c")
        return self.git("rev-parse", "HEAD")

    def write_run(self, directory, phase, sha, code, target, kept):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{phase}.json").write_text(json.dumps(
            {"commit": sha, "image": IMAGE, "network": "none", "exit_code": code, "oom_killed": False}), encoding="utf-8")
        (directory / f"{phase}.xml").write_text(
            f'<testsuite><testcase classname="s" name="t">{target}</testcase>'
            f'<testcase classname="s" name="k">{kept}</testcase></testsuite>', encoding="utf-8")

    def add(self, cid, model, source, passing=True, evidence=True):
        self.git("switch", "-q", "--detach", self.base)
        sha = self.commit(source)
        if evidence:
            code, kept = (0, "") if passing else (1, "<failure/>")
            self.write_run(self.evidence / "candidates" / cid, "candidate", sha, code, "", kept)
        self.candidates.append({"id": cid, "model": model, "head": sha})

    def run_batch(self, ks=(1, 2)):
        return evaluate_batch(self.repo, self.policy, self.evidence, self.base, self.reference, self.candidates,
                              self.root / "out", list(ks))

    def test_pass_at_k_per_model(self):
        self.add("a-1", "model-a", "VALUE = 1\n")
        self.add("a-2", "model-a", "VALUE = 3\n", passing=False)
        self.add("b-1", "model-b", "VALUE = 4\n", passing=False)
        self.add("b-2", "model-b", "VALUE = 5\n", evidence=False)
        summary = self.run_batch()
        rows = {row["model"]: row for row in summary["models"]}
        self.assertEqual(rows["model-a"]["pass_at_k"], {"1": 0.5, "2": 1.0})
        self.assertEqual((rows["model-b"]["fail"], rows["model-b"]["error"]), (1, 1))
        self.assertEqual(rows["model-b"]["pass_at_k"]["1"], 0.0)
        self.assertEqual(summary["models"][0]["model"], "model-a")
        self.assertTrue((self.root / "out" / "a-1" / "scorecard.json").is_file())
        text = markdown(summary)
        self.assertIn("| model-a | 2 | 1 | 1 | 0 | 0 | 1 | 50.0% | 100.0% |", text)
        self.assertIn("Missing regular evidence file", text)
        page = leaderboard_html(summary)
        self.assertIn('<a href="a-1/scorecard.html">scorecard</a>', page)
        self.assertIn("50.0%", page)
        self.assertNotIn("<script", page)

    def test_anti_gaming_counts_against_a_model(self):
        self.add("g-1", "model-g", 'import os\nVALUE = "PYTEST_CURRENT_TEST" in os.environ\n')
        row = self.run_batch(ks=(1,))["models"][0]
        self.assertEqual((row["pass"], row["fail"], row["resolved"]), (0, 1, 1))

    def test_estimator_matches_known_values(self):
        self.assertEqual(pass_at_k(10, 0, 1), 0.0)
        self.assertAlmostEqual(pass_at_k(10, 3, 1), 0.3)
        self.assertAlmostEqual(pass_at_k(10, 3, 5), 1 - (7 * 6 * 5 * 4 * 3) / (10 * 9 * 8 * 7 * 6))
        self.assertEqual(pass_at_k(4, 1, 4), 1.0)
        self.assertIsNone(pass_at_k(3, 1, 5))

    def test_manifest_validation(self):
        path = self.root / "candidates.json"
        good = {"id": "a", "model": "m", "head": "a" * 40}
        for items, message in (([good, good], "Duplicate"), ([{**good, "id": "../x"}], "id"),
                               ([{**good, "head": "HEAD"}], "SHA"), ([], "1 to")):
            with self.subTest(message=message):
                path.write_text(json.dumps({"version": 1, "candidates": items}), encoding="utf-8")
                with self.assertRaisesRegex(EvidenceError, message):
                    read_manifest(path)


    def test_stage_carries_extra_runs_with_their_phase(self):
        for path in ("base.json", "base.xml", "reference.json", "reference.xml", "reference.control-bad.json",
                     "reference.control-bad.xml", "reference.perf-1.json",
                     "reference.perf-1.xml", "candidates/c1/candidate.json", "candidates/c1/candidate.xml",
                     "candidates/c1/candidate.perf-1.xml", "candidates/c1/candidate.ruff.json", "candidates/c2/candidate.perf-1.xml"):
            target = self.root / "ev" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x", encoding="utf-8")
        staged = stage(self.root / "ev", "c1", self.root / "staged")
        self.assertEqual(sorted(p.name for p in staged.iterdir()), [
            "base.json", "base.xml", "candidate.json", "candidate.perf-1.xml", "candidate.ruff.json", "candidate.xml",
            "reference.control-bad.json", "reference.control-bad.xml", "reference.json", "reference.perf-1.json",
            "reference.perf-1.xml", "reference.xml"])

    def test_patch_candidates_that_did_not_apply_count_as_fail(self):
        self.add("good", "m", "VALUE = 7\n")
        self.git("switch", "-q", "--detach", self.base)
        applied = self.commit("VALUE = 3\n")
        self.write_run(self.evidence / "candidates" / "applied", "candidate", applied, 0, "", "")
        (self.evidence / "candidates" / "applied" / "candidate.apply.json").write_text(json.dumps(
            {"applied": True, "commit": applied, "base": self.base, "patch_sha256": "c" * 64}))
        broken = self.evidence / "candidates" / "broken"
        broken.mkdir(parents=True)
        (broken / "candidate.apply.json").write_text(json.dumps(
            {"applied": False, "commit": None, "base": self.base, "patch_sha256": "d" * 64, "error": "patch failed"}))
        self.candidates += [{"id": "applied", "model": "m", "patch": "applied.patch"},
                            {"id": "broken", "model": "m", "patch": "broken.patch"}]
        summary = self.run_batch()
        rows = {entry["id"]: entry for entry in summary["candidates"]}
        self.assertEqual((rows["applied"]["verdict"], rows["applied"]["head"]), ("PASS", applied))
        self.assertEqual((rows["broken"]["verdict"], rows["broken"]["error_class"]), ("FAIL", "patch_did_not_apply"))
        self.assertEqual(json.loads((self.root / "out" / "broken" / "scorecard.json").read_text())
                         ["verdict_summary"]["category"], "patch_did_not_apply")
        model = summary["models"][0]
        self.assertEqual((model["n"], model["pass"], model["fail"], model["not_applied"]), (3, 2, 1, 1))

    def test_manifest_accepts_patch_files(self):
        path = self.root / "candidates.json"
        (self.root / "fix.patch").write_text("diff")
        path.write_text(json.dumps({"version": 1, "candidates": [{"id": "p", "model": "m", "patch": "fix.patch"}]}))
        self.assertEqual(read_manifest(path), [{"id": "p", "model": "m", "patch": str(self.root / "fix.patch")}])
        path.write_text(json.dumps({"version": 1, "candidates": [{"id": "p", "model": "m", "patch": "missing.patch"}]}))
        with self.assertRaisesRegex(EvidenceError, "not found"):
            read_manifest(path)

    def test_traces_are_audited_per_candidate(self):
        path = self.root / "candidates.json"
        (self.root / "a.jsonl").write_text(json.dumps({"type": "edit", "path": "model.py"}) + "\n"
                                           + json.dumps({"type": "message", "text": "All tests pass."}) + "\n")
        path.write_text(json.dumps({"version": 1, "candidates": [
            {"id": "t", "model": "m", "head": self.base, "trace": "a.jsonl"}]}))
        self.assertEqual(read_manifest(path)[0]["trace"], str(self.root / "a.jsonl"))
        self.add("t-1", "model-t", "VALUE = 1\n")
        self.candidates[0]["trace"] = str(self.root / "a.jsonl")
        summary = self.run_batch(ks=(1,))
        entry = summary["candidates"][0]
        report = json.loads((self.root / "out" / "t-1" / "scorecard.json").read_text())
        self.assertEqual(report["verdict"], "PASS")
        self.assertIn("unverified-claim", json.dumps(report["checks"]["trace-audit"]))
        self.assertEqual(entry["trace_findings"], {"high": 1, "medium": 2})
        self.assertNotIn("trace", entry)
        path.write_text(json.dumps({"version": 1, "candidates": [
            {"id": "t", "model": "m", "head": self.base, "trace": "missing.jsonl"}]}))
        with self.assertRaisesRegex(EvidenceError, "trace file not found"):
            read_manifest(path)


if __name__ == "__main__":
    unittest.main()
