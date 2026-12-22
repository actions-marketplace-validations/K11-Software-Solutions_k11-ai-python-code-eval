from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest

from unittest import mock
import json

from k11_eval import collect
from k11_eval import score
import sys
from k11_eval.collect import CollectError, docker_command, export_snapshot, normalize_static, parse_env


class CollectTests(unittest.TestCase):
    def test_pr_collects_only_base_and_candidate_with_the_same_suite(self):
        base, head = "a" * 40, "b" * 40

        def fake_capture(repo, image, evidence, phase, sha, **options):
            record = {"exit_code": 0, "commit": sha}
            (evidence / f"{phase}.json").write_text(json.dumps(record), encoding="utf-8")
            return record

        with TemporaryDirectory() as temp:
            root = Path(temp)
            policy = root / "policy.json"
            policy.write_text(json.dumps({"version": 1, "mode": "pr", "allow_changes": ["*.py"]}), encoding="utf-8")
            with (mock.patch.object(collect, "resolve_image", return_value="sha256:" + "a" * 64),
                  mock.patch.object(score, "sha_commit", side_effect=lambda repo, sha: sha),
                  mock.patch.object(score, "git"),
                  mock.patch.object(collect, "changed_python", return_value=[]),
                  mock.patch.object(collect, "capture", side_effect=fake_capture) as capture):
                rc = collect.main(["--mode", "pr", "--repo", temp, "--image", "test", "--base", base,
                                   "--head", head, "--policy", str(policy), "--evidence", str(root / "evidence")])
            self.assertEqual(rc, 0)
            self.assertEqual([call.args[3:5] for call in capture.call_args_list], [("base", base), ("candidate", head)])
            self.assertEqual(capture.call_args_list[0].kwargs, capture.call_args_list[1].kwargs)
            manifest = score.read_json(root / "evidence/manifest.json")
            self.assertEqual(manifest["commits"], {"base": base, "candidates": {".": head}})
            self.assertEqual(manifest["options"]["mode"], "pr")

    def test_collects_named_controls_in_manifest_without_candidate_reruns(self):
        base, reference, head, control = (letter * 40 for letter in "abcd")
        phases = {}

        def fake_capture(repo, image, evidence, phase, sha, **options):
            phases[phase] = (sha, options)
            record = {"exit_code": 1 if phase.startswith("reference.control-") else 0, "commit": sha}
            (evidence / f"{phase}.json").write_text(json.dumps(record), encoding="utf-8")
            (evidence / f"{phase}.xml").write_text("<testsuite/>", encoding="utf-8")
            return record

        with TemporaryDirectory() as temp:
            root = Path(temp)
            policy = root / "policy.json"
            policy.write_text(json.dumps({"test_sensitivity": {"controls": [
                {"id": "wrong-input", "commit": control, "expected_failures": ["suite::test_input"]},
                {"id": "missing", "commit": "e" * 40, "expected_failures": ["suite::test_input"]}]}}), encoding="utf-8")
            with (mock.patch.object(collect, "resolve_image", return_value="sha256:" + "a" * 64),
                  mock.patch.object(collect, "changed_python", return_value=[]),
                  mock.patch.object(score, "sensitivity_commit", side_effect=[control, ValueError("control unavailable")]),
                  mock.patch.object(collect, "capture", side_effect=fake_capture)):
                rc = collect.main(["--repo", temp, "--image", "test", "--base", base, "--reference", reference,
                                   "--head", head, "--repeat", "2", "--policy", str(policy),
                                   "--evidence", str(root / "evidence")])
            self.assertEqual(rc, 0)
            self.assertEqual(phases["reference"][1]["pytest_args"], phases["reference.control-wrong-input"][1]["pytest_args"])
            self.assertNotIn("repeat", phases["reference.control-wrong-input"][1])
            manifest = score.read_json(root / "evidence/manifest.json")
            self.assertEqual(manifest["commits"]["test_sensitivity"], {"wrong-input": control})
            self.assertIn("reference.control-wrong-input.xml", manifest["files"])
            self.assertNotIn("reference.control-missing.xml", manifest["files"])

    def test_snapshot_comes_from_git_objects_not_the_worktree(self):
        with TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            repo.mkdir()
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            subprocess.run([*git, "init", "-q"], check=True)
            (repo / "units.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*git, "commit", "-qm", "c"], check=True)
            sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            (repo / "units.py").write_text("VALUE = 'dirty'\n", encoding="utf-8")
            out = export_snapshot(repo, sha, Path(temp) / "case")
            self.assertEqual((out / "units.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            with self.assertRaisesRegex(CollectError, "full lowercase"):
                export_snapshot(repo, "HEAD", Path(temp) / "other")

    def test_docker_command_is_locked_down_and_never_shell_interpolates_args(self):
        command = docker_command("n", "sha256:" + "a" * 64, "/tmp/case", "/tmp/suite", ["-k", "a; rm -rf /"],
                                 {"PYTHONPATH": "/x"})
        joined = " ".join(command)
        for flag in ("--network none", "--read-only", "--cap-drop ALL", "no-new-privileges", "--pids-limit 128"):
            self.assertIn(flag, joined)
        self.assertIn("target=/suite,readonly", joined)
        self.assertIn("PYTHONPATH=/x", command)
        self.assertNotIn("PYTHONPATH=/case", command)
        self.assertEqual(command[-3:], ["k11", "-k", "a; rm -rf /"])

    def test_mount_paths_and_env_are_validated(self):
        with self.assertRaisesRegex(CollectError, "commas"):
            docker_command("n", "img", "/tmp/a,b")
        self.assertEqual(parse_env(["A=1", "B=x=y"]), {"A": "1", "B": "x=y"})
        with self.assertRaises(CollectError):
            parse_env(["bad name=1"])

    def test_plugin_mount_and_static_output_parsing(self):
        command = docker_command("n", "img", "/tmp/case", plugin=True, env={"PYTHONPATH": "/x"})
        self.assertIn("PYTHONPATH=/x:/k11", command)
        self.assertEqual(command[-3:], ["-p", "k11_order", "/suite"])
        ruff = b'[{"filename": "/case/pkg/m.py", "location": {"row": 4, "column": 1}, "code": "F401", "message": "unused"}]'
        self.assertEqual(normalize_static("ruff", ruff), [{"path": "pkg/m.py", "line": 4, "code": "F401", "message": "unused"}])
        mypy = b'pkg/m.py:3: error: Incompatible return value type (got "int", expected "str")  [return-value]\nnote line\n'
        self.assertEqual(normalize_static("mypy", mypy), [{"path": "pkg/m.py", "line": 3, "code": "return-value",
                                                           "message": 'Incompatible return value type (got "int", expected "str")'}])

    def test_plugin_ids_match_pytest_junit_ids(self):
        try:
            import pytest  # noqa: F401
        except ImportError:
            self.skipTest("pytest is not installed")
        import os, sys
        from score import parse_junit
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pkg").mkdir()
            (root / "pkg" / "test_x.py").write_text(
                "import pytest\nclass TestA:\n    def test_m(self):\n        pass\n"
                "@pytest.mark.parametrize('v', [1, 'a b'])\ndef test_p(v):\n    pass\ndef test_plain():\n    pass\n",
                encoding="utf-8")
            plugin = str(Path(__file__).resolve().parents[1] / "k11_eval" / "pytest_plugin")
            env = {**os.environ, "PYTHONPATH": plugin, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
            subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml", str(root / "all.xml"), "pkg"],
                           cwd=root, env=env, capture_output=True, check=True)
            ids = sorted(parse_junit(root / "all.xml"))
            self.assertEqual(len(ids), 4)
            for test in ids:
                run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "k11_order",
                                      "--junitxml", str(root / "one.xml"), "pkg"], cwd=root,
                                     env={**env, "K11_SELECT": test}, capture_output=True)
                self.assertEqual(run.returncode, 0, run.stdout)
                self.assertEqual(list(parse_junit(root / "one.xml")), [test])


    def test_performance_runs_time_only_the_policy_tests(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            policy = root / "policy.json"
            policy.write_text(json.dumps({"performance": {"tests": ["suite::test_big"]}}), encoding="utf-8")
            self.assertEqual(collect.performance_tests(policy), ["suite::test_big"])
            policy.write_text(json.dumps({"fail_to_pass": []}), encoding="utf-8")
            with self.assertRaises(CollectError):
                collect.performance_tests(policy)
            details = {"Image": "sha256:" + "1" * 64, "HostConfig": {"NetworkMode": "none"}, "State": {"OOMKilled": False}}
            commands = []

            def fake_run(command, name, timeout, label):
                commands.append(command)
                return 0, b"<testsuite/>", b"", details

            with mock.patch.object(collect, "export_snapshot", side_effect=lambda repo, sha, dest: dest), \
                    mock.patch.object(collect, "run_container", side_effect=fake_run):
                for phase in ("base", "candidate"):
                    collect.capture(root, "img", root / "ev", phase, "a" * 40, perf_tests=["suite::test_big"], perf_runs=2)
            names = sorted(path.name for path in (root / "ev").glob("*.json"))
            self.assertEqual(names, ["base.json", "candidate.json", "candidate.perf-1.json", "candidate.perf-2.json"])
            record = json.loads((root / "ev" / "candidate.perf-2.json").read_text())
            self.assertEqual((record["perf"], record["run"]), (["suite::test_big"], 2))
            self.assertIn("K11_SELECT=suite::test_big", commands[-1])
            self.assertIn("/k11", " ".join(commands[-1]))

    def test_go_and_jest_output_become_junit(self):
        go = b"\n".join([
            b'{"Action":"run","Package":"example.com/units","Test":"TestWhole"}',
            b'{"Action":"output","Package":"example.com/units","Test":"TestFraction","Output":"units_test.go:9: got 0\\n"}',
            b'{"Action":"pass","Package":"example.com/units","Test":"TestWhole"}',
            b'{"Action":"fail","Package":"example.com/units","Test":"TestFraction"}',
            b'{"Action":"skip","Package":"example.com/units","Test":"TestSlow"}',
            b'{"Action":"fail","Package":"example.com/units"}',
            b'{"ImportPath":"example.com/broken","Action":"build-output","Output":"broken.go:3: undefined: x\\n"}',
            b'{"Action":"fail","Package":"example.com/broken"}', b"not json"])
        with TemporaryDirectory() as temp:
            path = Path(temp) / "go.xml"
            path.write_bytes(collect.go_to_junit(go, "k11"))
            outcomes, messages = score.parse_junit(path, details=True)
        self.assertEqual(outcomes, {"example.com/units::TestFraction": "failure", "example.com/units::TestSlow": "skipped",
                                    "example.com/units::TestWhole": "pass", "example.com/broken::[build]": "error"})
        self.assertIn("got 0", messages["example.com/units::TestFraction"])
        self.assertIn("undefined: x", messages["example.com/broken::[build]"])
        jest = json.dumps({"testResults": [
            {"name": "/case/units.test.js", "status": "failed", "assertionResults": [
                {"ancestorTitles": ["minutes"], "title": "converts fractions", "status": "failed",
                 "failureMessages": ["Expected: 30"]},
                {"ancestorTitles": [], "title": "whole", "status": "passed", "failureMessages": []},
                {"ancestorTitles": [], "title": "later", "status": "todo"}]},
            {"name": "/suite/broken.test.js", "status": "failed", "message": "SyntaxError", "assertionResults": []}]}).encode()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "jest.xml"
            path.write_bytes(collect.jest_to_junit(b"noise " + jest, "k11"))
            outcomes = score.parse_junit(path)
        self.assertEqual(outcomes, {"units.test.js::minutes > converts fractions": "failure", "units.test.js::whole": "pass",
                                    "units.test.js::later": "skipped", "broken.test.js::[suite]": "error"})
        xml, note = collect.convert_output("jest", b"garbage", "k11")
        self.assertEqual(xml, b"")
        self.assertIn(b"raw jest output", note)
        self.assertEqual(collect.convert_output("pytest", b"<testsuite/>", "k11"), (b"<testsuite/>", b""))

    def test_runner_scripts_and_command_runner(self):
        details = {"Image": "sha256:" + "1" * 64, "HostConfig": {"NetworkMode": "none"}, "State": {"OOMKilled": False}}
        commands = []

        def fake_run(command, name, timeout, label):
            commands.append(command)
            return 0, b"<testsuite/>", b"", details

        with TemporaryDirectory() as temp, \
                mock.patch.object(collect, "export_snapshot", side_effect=lambda repo, sha, dest: dest), \
                mock.patch.object(collect, "run_container", side_effect=fake_run):
            root = Path(temp)
            collect.capture(root, "img", root / "go", "base", "a" * 40, pytest_args=["./..."], runner="go")
            collect.capture(root, "img", root / "cmd", "base", "a" * 40, pytest_args=[], runner="command",
                            test_command="mvn -q test && cp target/report.xml \"$K11_JUNIT\"")
            self.assertEqual(json.loads((root / "cmd" / "base.json").read_text())["runner"], "command")
        go, cmd = commands
        self.assertIn("go test -json", " ".join(go))
        self.assertIn("GOCACHE=/tmp/k11-go-cache", go)
        self.assertIn("/tmp:rw,exec,nosuid,size=2g", go)
        self.assertEqual(cmd[cmd.index("--tmpfs") + 1], "/tmp")
        self.assertEqual(go[-1], "./...")
        self.assertIn("K11_JUNIT=/tmp/k11-results.xml", cmd)
        self.assertIn("mvn -q test", cmd[-2])

    def test_api_checks_run_the_probe_on_base_and_candidate(self):
        details = {"Image": "sha256:" + "1" * 64, "HostConfig": {"NetworkMode": "none"}, "State": {"OOMKilled": False}}
        commands = []
        probe = b'{"findings": [{"path": "m.py", "line": 2, "kind": "missing-attribute", "name": "math.nope"}], "errors": []}'

        def fake_run(command, name, timeout, label):
            commands.append(command)
            return (0, probe, b"", details) if label.endswith(".api") else (0, b"<testsuite/>", b"", details)

        with TemporaryDirectory() as temp, \
                mock.patch.object(collect, "run_container", side_effect=fake_run):
            root = Path(temp)

            def snapshot(repo, sha, dest):
                dest.mkdir(parents=True)
                (dest / "m.py").write_text("import math\n")
                return dest

            with mock.patch.object(collect, "export_snapshot", side_effect=snapshot):
                for phase in ("reference", "candidate"):
                    collect.capture(root, "img", root / "ev", phase, "a" * 40, api_paths=["m.py", "gone.py"])
            result = json.loads((root / "ev" / "candidate.api.json").read_text())
        self.assertFalse((root / "ev" / "reference.api.json").exists())
        self.assertEqual((result["paths"], result["findings"][0]["name"]), (["m.py"], "math.nope"))
        self.assertIn("/k11/k11_api_probe.py", commands[-1][-3])
        self.assertIn("target=/k11,readonly", " ".join(commands[-1]))

    def test_api_probe_reports_names_that_do_not_exist(self):
        probe = Path(collect.__file__).resolve().parent / "pytest_plugin" / "k11_api_probe.py"
        with TemporaryDirectory() as temp:
            (Path(temp) / "m.py").write_text(
                "import math\nimport json\nimport not_a_real_pkg_k11\nfrom collections import Nope\n"
                "try:\n    import ujson_k11\nexcept ImportError:\n    ujson_k11 = None\n"
                "def f(x):\n    return math.fsum_seconds(x), math.floor(x), sorted(x, reverse=True), "
                "json.dumps(x, indent=2), math.isclose(1, 2, tolerance=3)\n", encoding="utf-8")
            result = subprocess.run([sys.executable, str(probe), "m.py"], cwd=temp, capture_output=True, text=True)
        names = {(item["kind"], item["name"]) for item in json.loads(result.stdout)["findings"]}
        self.assertEqual(names, {("missing-module", "not_a_real_pkg_k11"), ("missing-name", "collections.Nope"),
                                 ("missing-attribute", "math.fsum_seconds"),
                                 ("unexpected-keyword", "math.isclose(tolerance=...)")})

    def git_repo(self, temp):
        repo = Path(temp) / "repo"
        repo.mkdir()
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q"], check=True)
        (repo / "units.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "c"], check=True)
        return repo, subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    def test_candidate_patch_is_applied_without_a_checkout(self):
        with TemporaryDirectory() as temp:
            repo, base = self.git_repo(temp)
            patch = Path(temp) / "fix.patch"
            patch.write_text("--- a/units.py\n+++ b/units.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n", encoding="utf-8")
            record = collect.apply_patch(repo, base, patch)
            self.assertTrue(record["applied"])
            self.assertEqual(collect.apply_patch(repo, base, patch)["commit"], record["commit"])  # deterministic
            show = subprocess.check_output(["git", "-C", str(repo), "show", f"{record['commit']}:units.py"], text=True)
            self.assertEqual(show, "VALUE = 2\n")
            self.assertEqual((repo / "units.py").read_text(), "VALUE = 1\n")
            patch.write_text("--- a/units.py\n+++ b/units.py\n@@ -1 +1 @@\n-VALUE = 7\n+VALUE = 2\n", encoding="utf-8")
            bad = collect.apply_patch(repo, base, patch)
            self.assertEqual((bad["applied"], bad["commit"]), (False, None))
            self.assertIn("patch", bad["error"])
            patch.write_text("", encoding="utf-8")
            self.assertFalse(collect.apply_patch(repo, base, patch)["applied"])

    def test_manifest_lists_every_evidence_file(self):
        with TemporaryDirectory() as temp:
            evidence = Path(temp)
            (evidence / "base.json").write_text("{}")
            (evidence / "candidates" / "c1").mkdir(parents=True)
            (evidence / "candidates" / "c1" / "candidate.xml").write_text("<testsuite/>")
            github = {f"GITHUB_{key}": "" for key in ("RUN_ATTEMPT", "WORKFLOW_REF", "SHA", "SERVER_URL")}
            with mock.patch.dict("os.environ", {**github, "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "7"}):
                path = collect.write_manifest(evidence, "sha256:" + "1" * 64, {"base": "a"}, {"runner": "pytest"})
            manifest = json.loads(path.read_text())
            self.assertEqual(sorted(manifest["files"]), ["base.json", "candidates/c1/candidate.xml"])
            self.assertEqual(manifest["github"], {"repository": "o/r", "run_id": "7"})
            details, issues = score.verify_manifest(evidence, True)
            self.assertEqual((details["verified"], issues), (True, []))


if __name__ == "__main__":
    unittest.main()
