"""Plugins, JSON Schemas and the k11-eval command."""

from contextlib import redirect_stdout
from pathlib import Path
import io
import json
import subprocess
import sys
import unittest

from k11_eval import __version__, cli, plugins, schemas
from k11_eval.plugins import Check, CheckResult

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_score  # noqa: E402 - the module, so its TestCase is not collected twice

try:
    import jsonschema  # noqa: F401
except ImportError:  # pragma: no cover - CI installs it
    jsonschema = None

ROOT = Path(__file__).resolve().parents[1]


class Flag(Check):
    name = "flag-model"

    def run(self, context):
        if "model.py" in context.changed:
            return CheckResult("git", "NEEDS_REVIEW", notes=["model.py changed"], secondary=["flagged model.py"],
                               details={"seen": sorted(context.commits)})
        return None


class Reader(Check):
    name = "reader"

    def run(self, context):
        return CheckResult("python", details={phase: (context.read_file(phase, "model.py") or b"").decode()
                                              for phase in ("base", "candidate")}
                           | {"missing": context.read_file("candidate", "nope.py")})


class Lenient(Check):
    name = "lenient"

    def run(self, context):
        return CheckResult("testing", "PASS")


class Broken(Check):
    name = "broken"

    def run(self, context):
        raise RuntimeError("boom")


class PluginScoreTests(unittest.TestCase):
    """Reuses the scorer's Git and evidence fixture."""

    git = test_score.ScoreTests.git
    commit = test_score.ScoreTests.commit
    write_run = test_score.ScoreTests.write_run
    report = test_score.ScoreTests.report

    def setUp(self):
        test_score.ScoreTests.setUp(self)
        for check in (Flag, Reader, Lenient, Broken):
            plugins.register_check(check)
            self.addCleanup(plugins.unregister_check, check.name)

    def set_checks(self, names, settings=None):
        policy = json.loads(self.policy.read_text(encoding="utf-8"))
        policy["checks"] = names
        if settings is not None:
            policy["check_settings"] = settings
        self.policy.write_text(json.dumps(policy), encoding="utf-8")

    def test_third_party_checks_only_run_when_enabled(self):
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["checks"], {})

    def test_enabled_check_makes_an_area_stricter(self):
        self.set_checks(["flag-model"])
        report = self.report()
        self.assertEqual(report["verdict"], "NEEDS_REVIEW")
        git = next(area for area in report["areas"] if area["id"] == "git")
        self.assertEqual(git["status"], "NEEDS_REVIEW")
        self.assertIn("model.py changed", " ".join(git["notes"]))
        self.assertEqual(report["checks"]["flag-model"]["details"], {"seen": ["base", "candidate", "reference"]})

    def test_checks_read_files_from_git_objects(self):
        self.set_checks(["reader"])
        report = self.report()
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["checks"]["reader"]["details"],
                         {"base": "VALUE = 0\n", "candidate": "VALUE = 1\n", "missing": None})

    def test_checks_cannot_relax_an_area(self):
        self.set_checks(["lenient"])
        self.write_run("candidate", self.head, 1, '', '<failure/>')
        report = self.report()
        self.assertEqual(report["verdict"], "FAIL")
        self.assertIn("invalid area or status", json.dumps(report))

    def test_missing_or_broken_check_needs_review(self):
        for name, message in (("not-installed", "not installed"), ("broken", "RuntimeError: boom")):
            with self.subTest(name=name):
                self.set_checks([name])
                report = self.report()
                self.assertEqual(report["verdict"], "NEEDS_REVIEW")
                self.assertIn(message, json.dumps(report))

    def test_policy_rejects_bad_check_lists(self):
        from k11_eval.score import EvidenceError
        self.set_checks("flag-model")
        with self.assertRaises(EvidenceError):
            self.report()

    @unittest.skipIf(jsonschema is None, "jsonschema is not installed")
    def test_fresh_scorecard_matches_its_schema(self):
        self.set_checks(["flag-model"])
        self.assertEqual(schemas.validate("scorecard", self.report()), [])
        for phase in ("base", "reference", "candidate"):
            run = json.loads((self.root / f"{phase}.json").read_text(encoding="utf-8"))
            self.assertEqual(schemas.validate("run", run), [], phase)


class RunnerTests(unittest.TestCase):
    def test_built_in_runners_are_registered(self):
        from k11_eval import collect  # noqa: F401 - registers the runners
        found = plugins.runners()
        self.assertTrue({"pytest", "go", "jest", "command"} <= set(found))
        self.assertTrue(found["pytest"].pytest_plugin)
        self.assertIsNone(found["command"].script)
        self.assertIn("exec", found["go"].tmpfs)


@unittest.skipIf(jsonschema is None, "jsonschema is not installed")
class SchemaTests(unittest.TestCase):
    def test_pr_policy_and_scorecard_omit_reference_requirements(self):
        policy = {"version": 1, "allow_changes": ["src/*"]}
        self.assertTrue(schemas.validate("policy", policy))
        self.assertEqual(schemas.validate("policy", {**policy, "mode": "pr"}), [])
        self.assertTrue(schemas.validate("policy", {**policy, "mode": "pr", "holdout": []}))
        card = json.loads((ROOT / "samples/good/scorecard.json").read_text(encoding="utf-8"))
        del card["commits"]["reference"]
        for row in card["test_comparisons"]:
            del row["reference"]
            row["group"] = "PR_OBSERVED"
        self.assertTrue(schemas.validate("scorecard", card))
        self.assertEqual(schemas.validate("scorecard", {**card, "mode": "pr"}), [])
    def test_policy_schema_accepts_opt_in_rubrics_and_rejects_empty_declarations(self):
        policy = {"version": 1, "fail_to_pass": ["test_suite::test_target"], "pass_to_pass": ["test_suite::test_kept"],
                  "allow_changes": ["units.py"], "contract_compatibility": {"python_calls": [
                      {"path": "units.py", "symbol": "convert", "keywords": ["minutes"]}],
                      "tests": ["test_suite::test_kept"]}, "test_sensitivity": {"controls": [
                          {"id": "drops-zero", "commit": "a" * 40, "expected_failures": ["test_suite::test_kept"]}]}}
        self.assertEqual(schemas.validate("policy", policy), [])
        for key in ("contract_compatibility", "test_sensitivity"):
            with self.subTest(key=key):
                self.assertTrue(schemas.validate("policy", {**policy, key: {}}))

    def test_every_schema_is_valid_and_versioned(self):
        for name in schemas.NAMES:
            with self.subTest(name=name):
                schema = schemas.load(name)
                jsonschema.Draft202012Validator.check_schema(schema)
                self.assertTrue(schema["$id"].endswith(f"{name}-v1.schema.json"))

    def test_shipped_policies_match(self):
        policies = [*ROOT.glob("demo/*policy*.json"), *ROOT.glob("dataset/tasks/*/policy.json")]
        self.assertTrue(policies)
        for path in policies:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertEqual(schemas.validate("policy", json.loads(path.read_text(encoding="utf-8"))), [])

    def test_sample_scorecards_match(self):
        cards = list(ROOT.glob("samples/*/scorecard.json"))
        self.assertTrue(cards)
        for path in cards:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertEqual(schemas.validate("scorecard", json.loads(path.read_text(encoding="utf-8"))), [])

    def test_unknown_policy_keys_are_reported(self):
        self.assertTrue(schemas.validate("policy", {"version": 1, "fail_to_pass": [], "typo_key": 1}))


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(list(args))
        return code, out.getvalue()

    def test_version_and_help(self):
        self.assertEqual(self.run_cli("version"), (0, __version__ + "\n"))
        code, text = self.run_cli("--help")
        self.assertEqual(code, 0)
        self.assertIn("k11-eval score", text)

    def test_schema_and_plugins(self):
        code, text = self.run_cli("schema", "policy")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(text)["$id"], schemas.load("policy")["$id"])
        code, text = self.run_cli("plugins")
        self.assertEqual(code, 0)
        self.assertIn("runner  pytest", text)

    def test_unknown_schema_or_command_fails(self):
        from contextlib import redirect_stderr
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_cli("schema", "nope")[0], 2)
            self.assertEqual(self.run_cli("frobnicate")[0], 2)

    def test_module_and_shims_run(self):
        result = subprocess.run([sys.executable, "-m", "k11_eval", "version"], cwd=ROOT, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.stdout.strip(), __version__)
        for shim in ("score.py", "collect.py", "batch.py", "publish.py", "judge.py"):
            with self.subTest(shim=shim):
                result = subprocess.run([sys.executable, "-I", str(ROOT / shim), "--help"], capture_output=True,
                                        text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_shim_module_is_the_package_module(self):
        sys.path.insert(0, str(ROOT))
        try:
            import importlib
            shim = importlib.import_module("score")
            from k11_eval import score
            self.assertIs(shim, score)
        finally:
            sys.path.remove(str(ROOT))
            sys.modules.pop("score", None)


if __name__ == "__main__":
    unittest.main()
