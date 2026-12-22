"""Collect trusted Docker test evidence for base, reference and candidate commits.

Run this on the trusted side of a benchmark: the image and the test suite come from the maintainer,
each commit is exported from Git (never checked out or built), and the tests run in a network-disabled,
read-only, resource-limited container. The evidence files it writes are the input to score.py, and
manifest.json records a SHA-256 digest of each one so the scorer can tell if any changed afterwards.

The default runner is pytest. --runner go and --runner jest convert `go test -json` and `jest --json`
output to JUnit XML on the trusted side, and --runner command runs any command that writes JUnit XML to
$K11_JUNIT. A candidate can be a commit (--head), a unified diff (--candidate-patch, applied to the base
commit without a checkout), or a manifest of many candidates (--candidates).
"""

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from uuid import uuid4
import xml.etree.ElementTree as ET

from . import mutate, score
from .plugins import Runner, register_runner, runners


PHASES = ("base", "reference", "candidate")
TIMEOUT_EXIT = 124
SCRIPT = ('python -m pytest -p no:cacheprovider -o junit_suite_name="$K11_SUITE_NAME" '
          '--junitxml=/tmp/k11-results.xml "$@" >&2; status=$?; '
          'if [ -f /tmp/k11-results.xml ]; then cat /tmp/k11-results.xml; fi; exit "$status"')
SNAPSHOT_LIMIT = 200_000_000
PATCH_LIMIT = 5_000_000


class CollectError(RuntimeError):
    pass


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, **kwargs)


def resolve_image(image):
    """Resolve a tag or ID to the immutable local image ID so all phases use the same image."""
    result = run("docker", "image", "inspect", "--format", "{{.Id}}", image, timeout=60, text=True)
    image_id = result.stdout.strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise CollectError(f"Could not resolve {image!r} to an immutable image ID")
    return image_id


def export_snapshot(repo, sha, destination):
    """Extract the commit's tree with Git archive, without a checkout, hooks or filters from the candidate."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise CollectError("Use full lowercase commit SHAs")
    archive = run("git", "-C", str(repo), "-c", "core.fsmonitor=false", "archive", "--format=tar", sha,
                  timeout=120).stdout
    if len(archive) > SNAPSHOT_LIMIT:
        raise CollectError(f"Snapshot of {sha} exceeds the size limit")
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(destination, filter="data")
    return destination


def mount(source, target):
    text = str(Path(source).resolve())
    if "," in text or "=" in text or '"' in text:
        raise CollectError(f"Mount path cannot contain commas, equals signs or quotes: {text}")
    return ["--mount", f"type=bind,source={text},target={target},readonly"]


PLUGIN_DIR = Path(__file__).resolve().parent / "pytest_plugin"
NOT_INSTALLED = 99
STATIC_SCRIPTS = {
    "ruff": ('cd /case && python -m ruff --version >/dev/null 2>&1 || exit 99; '
             'python -m ruff check --no-cache --output-format=json --exit-zero "$@"'),
    "mypy": ('cd /case && python -m mypy --version >/dev/null 2>&1 || exit 99; '
             'python -m mypy --no-incremental --cache-dir=/tmp/k11-mypy --show-error-codes --no-error-summary '
             '--no-color-output --no-pretty "$@"; status=$?; if [ "$status" -le 1 ]; then exit 0; fi; exit "$status"'),
}
MYPY_LINE = re.compile(r"^(?P<path>[^:\n]+\.pyi?):(?P<line>\d+)(?::\d+)?: error: (?P<message>.*?)(?:  \[(?P<code>[a-z0-9-]+)\])?$")


API_SCRIPT = ('cd /case && command -v python >/dev/null 2>&1 || exit 99; '
              'python /k11/k11_api_probe.py "$@" 2>/tmp/k11-probe.log; status=$?; cat /tmp/k11-probe.log >&2; exit "$status"')


def docker_command(name, image, case_dir, suite_dir=None, pytest_args=("/suite",), env=None,
                   memory="512m", pids=128, cpus="1", suite_name="k11", plugin=False, script=SCRIPT, tools=False,
                   tmpfs="/tmp"):
    environment = {"PYTHONPATH": "/case", "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
    command = ["docker", "run", "--name", name, "--network", "none", "--read-only", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges", "--memory", memory, "--memory-swap", memory,
               "--pids-limit", str(pids), "--cpus", str(cpus), "--tmpfs", tmpfs, *mount(case_dir, "/case")]
    if suite_dir:
        command += mount(suite_dir, "/suite")
    if plugin or tools:
        command += mount(PLUGIN_DIR, "/k11")
    if plugin:
        environment["PYTHONPATH"] = f"{environment.get('PYTHONPATH', '')}:/k11".lstrip(":")
        pytest_args = ["-p", "k11_order", *pytest_args]
    for key, value in {**environment, "K11_SUITE_NAME": suite_name}.items():
        command += ["--env", f"{key}={value}"]
    return [*command, image, "sh", "-c", script, "k11", *pytest_args]


def junit_document(suite_name, cases):
    """cases: (classname, name, outcome, message). outcome is pass, failure, error or skipped."""
    suite = ET.Element("testsuite", name=suite_name, tests=str(len(cases)),
                       failures=str(sum(case[2] == "failure" for case in cases)),
                       errors=str(sum(case[2] == "error" for case in cases)),
                       skipped=str(sum(case[2] == "skipped" for case in cases)))
    for classname, name, outcome, message in cases:
        case = ET.SubElement(suite, "testcase", classname=classname, name=name)
        if outcome != "pass":
            child = ET.SubElement(case, outcome, message=(message or outcome).splitlines()[0][:500] if message else outcome)
            child.text = (message or "")[:20000]
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(suite, encoding="utf-8")


def go_to_junit(raw, suite_name):
    """Convert `go test -json` events to JUnit: classname is the package import path, name is the test."""
    tests, outputs, packages, tested = {}, {}, {}, set()
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        package, test, action = event.get("Package") or event.get("ImportPath", ""), event.get("Test"), event.get("Action")
        package = package.split(" ")[0]
        if test:
            key = (package, test)
            if action == "output":
                outputs[key] = (outputs.get(key, "") + event.get("Output", ""))[-20000:]
            elif action in ("pass", "fail", "skip"):
                tests[key] = action
                tested.add(package)
        elif action == "build-output":
            packages.setdefault(package, ["", ""])[1] += event.get("Output", "")
        elif action in ("fail", "build-fail"):
            packages.setdefault(package, ["", ""])[0] = "fail"
        elif action == "output" and package:
            packages.setdefault(package, ["", ""])[1] += event.get("Output", "")
    outcome = {"pass": "pass", "fail": "failure", "skip": "skipped"}
    cases = [(package, test, outcome[action], outputs.get((package, test), ""))
             for (package, test), action in sorted(tests.items())]
    cases += [(package, "[build]", "error", text[-20000:] or "package failed before running tests")
              for package, (state, text) in sorted(packages.items()) if state == "fail" and package not in tested]
    return junit_document(suite_name, cases) if cases else b""


def jest_to_junit(raw, suite_name):
    """Convert `jest --json` results to JUnit: classname is the test file, name joins describe blocks and title."""
    start = raw.find(b"{")
    data = json.loads(raw[start:]) if start >= 0 else {}
    cases = []
    status = {"passed": "pass", "failed": "failure"}
    for result in data.get("testResults", []):
        path = str(result.get("name", ""))
        for prefix in ("/case/", "/suite/"):
            if path.startswith(prefix):
                path = path[len(prefix):]
        assertions = result.get("assertionResults") or []
        for item in assertions:
            title = " > ".join([*item.get("ancestorTitles", []), item.get("title", "")])
            cases.append((path, title, status.get(item.get("status"), "skipped"),
                          "\n".join(item.get("failureMessages") or [])))
        if result.get("status") == "failed" and not assertions:
            cases.append((path, "[suite]", "error", str(result.get("message") or "test file failed to run")))
    return junit_document(suite_name, cases) if cases else b""


def convert_output(runner, stdout, suite_name):
    """Return (JUnit XML bytes, note). Runners without a converter already print JUnit XML."""
    convert = runners()[runner].convert
    if convert is None:
        return stdout, b""
    try:
        converted = convert(stdout, suite_name)
    except (ValueError, TypeError, AttributeError) as exc:
        converted = b""
        note = f"\nk11 collector: could not convert {runner} output: {exc}\n".encode()
    else:
        note = b"" if converted else f"\nk11 collector: {runner} reported no tests\n".encode()
    return converted, note + b"\n--- raw " + runner.encode() + b" output ---\n" + stdout[-200_000:]


GO_SCRIPT = 'cd /case && go test -json "$@"'
JEST_SCRIPT = 'cd /case && jest --ci --json --watchman=false --cacheDirectory=/tmp/k11-jest "$@"'
register_runner(Runner("pytest", SCRIPT, "/suite", pytest_plugin=True))
# Go runs the test binary it builds in /tmp, so /tmp needs exec (Docker's --tmpfs default is noexec).
register_runner(Runner("go", GO_SCRIPT, "./...", tmpfs="/tmp:rw,exec,nosuid,size=2g", convert=go_to_junit,
                       env={"GOCACHE": "/tmp/k11-go-cache", "GOTMPDIR": "/tmp", "HOME": "/tmp", "GOTOOLCHAIN": "local",
                            "GOFLAGS": "-buildvcs=false", "CGO_ENABLED": "0"}))
register_runner(Runner("jest", JEST_SCRIPT, "", convert=jest_to_junit, env={"HOME": "/tmp"}))
register_runner(Runner("command", None, "", env={"K11_JUNIT": "/tmp/k11-results.xml"}))
RUNNERS = runners()


def run_container(command, name, timeout, label):
    """Run one container to completion and return (exit code, stdout, stderr, docker inspect details)."""
    try:
        try:
            result = subprocess.run(command, capture_output=True, timeout=timeout)
            code, stdout, stderr = result.returncode, result.stdout, result.stderr
        except subprocess.TimeoutExpired as exc:
            code, stdout = TIMEOUT_EXIT, b""
            stderr = (exc.stderr or b"") + f"\nk11 collector: timed out after {timeout}s\n".encode()
        inspect = subprocess.run(["docker", "inspect", name], capture_output=True, text=True, timeout=30)
        if inspect.returncode != 0:
            raise CollectError(f"{label}: container did not start: {stderr.decode('utf-8', 'replace')[-500:]}")
        return code, stdout, stderr, json.loads(inspect.stdout)[0]
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30, check=False)


def write_run(evidence, stem, sha, code, stdout, stderr, details, **extra):
    record = {"commit": sha, "image": details["Image"], "network": details["HostConfig"]["NetworkMode"],
              "exit_code": code, "oom_killed": details["State"]["OOMKilled"], **extra}
    (evidence / f"{stem}.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    (evidence / f"{stem}.xml").write_bytes(stdout)
    (evidence / f"{stem}.log").write_bytes(stderr)
    return record


def normalize_static(tool, stdout, case_prefix="/case/"):
    """Turn ruff JSON or mypy text output into [{path, line, code, message}]."""
    findings = []
    if tool == "ruff":
        for item in json.loads(stdout.decode("utf-8") or "[]"):
            path = str(item.get("filename", ""))
            findings.append({"path": path[len(case_prefix):] if path.startswith(case_prefix) else path,
                             "line": int((item.get("location") or {}).get("row") or 0),
                             "code": str(item.get("code") or "syntax"), "message": str(item.get("message", ""))})
    else:
        for line in stdout.decode("utf-8", "replace").splitlines():
            match = MYPY_LINE.match(line.strip())
            if match:
                findings.append({"path": match["path"], "line": int(match["line"]),
                                 "code": match["code"] or "error", "message": match["message"]})
    return findings


def capture(repo, image, evidence, phase, sha, suite_dir=None, pytest_args=("/suite",), env=None,
            memory="512m", pids=128, cpus="1", timeout=300, suite_name="k11", repeat=1, order_tests=None,
            static_paths=None, perf_tests=None, perf_runs=3, runner="pytest", test_command=None, api_paths=None,
            extra=None):
    """Run one phase and write {phase}.json/.xml/.log plus any reruns, order checks and static checks.

    repeat > 1 adds {phase}.rerun-N.*; order_tests (candidate only) adds candidate.reverse.* and
    candidate.isolated-N.* runs; static_paths adds {phase}.ruff.json and {phase}.mypy.json;
    perf_tests (reference and candidate only) adds {phase}.perf-N.* runs of just those tests, whose
    JUnit times the scorer compares. api_paths (base and candidate only) adds {phase}.api.json from
    pytest_plugin/k11_api_probe.py. runner picks pytest, go, jest or command (test_command writes JUnit to $K11_JUNIT).
    """
    spec = runners()[runner]
    script = spec.script or (f'{test_command} >&2; status=$?; if [ -f "$K11_JUNIT" ]; then cat "$K11_JUNIT"; fi; '
                                'exit "$status"')
    runner_env = dict(spec.env)
    evidence.mkdir(parents=True, exist_ok=True)
    settings = dict(memory=memory, pids=pids, cpus=cpus, suite_name=suite_name)
    with TemporaryDirectory(prefix=f"k11-{phase}-") as temp:
        Path(temp).chmod(0o755)  # the test image may run as an unprivileged user
        case_dir = export_snapshot(repo, sha, Path(temp) / "case")

        def run_tests(stem, run_env=None, plugin=False, **extra):
            name = f"k11-code-eval-{uuid4().hex}"
            command = docker_command(name, image, case_dir, suite_dir, list(pytest_args),
                                     {**runner_env, **(env or {}), **(run_env or {})}, plugin=plugin, script=script,
                                     tmpfs=spec.tmpfs, **settings)
            code, stdout, stderr, details = run_container(command, name, timeout, stem)
            stdout, note = convert_output(runner, stdout, suite_name)
            return write_run(evidence, stem, sha, code, stdout, stderr + note, details, runner=runner, **extra)

        record = run_tests(phase, **(extra or {}))
        for number in range(2, repeat + 1):
            run_tests(f"{phase}.rerun-{number}", run=number)
        if order_tests and phase == "candidate":
            run_tests(f"{phase}.reverse", {"K11_ORDER": "reverse"}, plugin=True, order="reverse")
            for number, test in enumerate(order_tests, 1):
                run_tests(f"{phase}.isolated-{number}", {"K11_SELECT": test}, plugin=True, selected=test)
        if perf_tests and phase in ("reference", "candidate"):
            for number in range(1, perf_runs + 1):
                run_tests(f"{phase}.perf-{number}", {"K11_SELECT": "\n".join(perf_tests)}, plugin=True,
                          perf=list(perf_tests), run=number)
        if api_paths is not None and phase in ("base", "candidate"):
            present = [path for path in api_paths if (case_dir / path).is_file()]
            result = {"tool": "api-probe", "commit": sha, "available": True, "exit_code": 0, "paths": present,
                      "findings": []}
            if present:
                name = f"k11-code-eval-{uuid4().hex}"
                command = docker_command(name, image, case_dir, None, present, env, script=API_SCRIPT, tools=True,
                                         **settings)
                code, stdout, stderr, _ = run_container(command, name, timeout, f"{phase}.api")
                (evidence / f"{phase}.api.log").write_bytes(stderr)
                result.update(exit_code=code, available=code != NOT_INSTALLED)
                if code == 0:
                    try:
                        data = json.loads(stdout.decode("utf-8"))
                        result["findings"] = [item for item in data["findings"] if isinstance(item, dict)]
                        result["errors"] = data.get("errors", [])
                    except (ValueError, KeyError, TypeError) as exc:
                        result.update(exit_code=-1, error=f"could not parse the API probe output: {exc}")
            (evidence / f"{phase}.api.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        if static_paths is not None:
            present = [path for path in static_paths if (case_dir / path).is_file()]
            for tool, script in STATIC_SCRIPTS.items():
                result = {"tool": tool, "commit": sha, "available": True, "exit_code": 0, "paths": present, "findings": []}
                if present:
                    name = f"k11-code-eval-{uuid4().hex}"
                    command = docker_command(name, image, case_dir, None, present, env, script=script, **settings)
                    code, stdout, stderr, _ = run_container(command, name, timeout, f"{phase}.{tool}")
                    (evidence / f"{phase}.{tool}.log").write_bytes(stderr)
                    result.update(exit_code=code, available=code != NOT_INSTALLED)
                    if code == 0:
                        try:
                            result["findings"] = normalize_static(tool, stdout)
                        except (ValueError, TypeError, AttributeError) as exc:
                            result.update(exit_code=-1, error=f"could not parse {tool} output: {exc}")
                (evidence / f"{phase}.{tool}.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return record


GIT_IDENTITY = {"GIT_AUTHOR_NAME": "K11 candidate patch", "GIT_AUTHOR_EMAIL": "k11@example.invalid",
                "GIT_COMMITTER_NAME": "K11 candidate patch", "GIT_COMMITTER_EMAIL": "k11@example.invalid",
                "GIT_AUTHOR_DATE": "1970-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "1970-01-01T00:00:00+0000"}


def apply_patch(repo, base, patch_path):
    """Apply a unified diff to the base tree in a private index (no checkout, hooks or filters).

    Returns a record for candidate.apply.json: applied, commit (a deterministic commit on top of base),
    patch_sha256, and error when git apply rejects the patch or the patch changes nothing.
    """
    data = Path(patch_path).read_bytes()
    if len(data) > PATCH_LIMIT:
        raise CollectError("--candidate-patch exceeds the 5 MB limit")
    record = {"applied": False, "commit": None, "base": base, "patch_sha256": hashlib.sha256(data).hexdigest()}
    with TemporaryDirectory(prefix="k11-apply-") as temp:
        env = {**os.environ, **GIT_IDENTITY, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        git = ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
        run(*git, "read-tree", base, env=env, timeout=120)
        result = subprocess.run([*git, "apply", "--cached", "--whitespace=nowarn", "-"], input=data, env=env,
                                capture_output=True, timeout=120)
        if result.returncode != 0:
            record["error"] = result.stderr.decode("utf-8", "replace").strip()[:1000] or "git apply failed"
            return record
        tree = run(*git, "write-tree", env=env, timeout=120, text=True).stdout.strip()
        if tree == run(*git, "rev-parse", f"{base}^{{tree}}", timeout=60, text=True).stdout.strip():
            record["error"] = "the patch changes nothing"
            return record
        commit = run(*git, "commit-tree", tree, "-p", base, "-m", f"K11 candidate patch {record['patch_sha256'][:12]}",
                     env=env, timeout=60, text=True).stdout.strip()
    record.update(applied=True, commit=commit)
    return record


def mutant_commits(repo, base, reference, limit):
    """Commits on top of the reference, each with one mutant of a line the reference fix changed.

    Returns [(record, sha)]; record is the mutant's id, path, line, operator and description (see mutate.py).
    """
    pairs = []
    for path in changed_python(repo, base, reference):
        after = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{reference}:{path}"], capture_output=True,
                               timeout=60)
        if after.returncode != 0:
            continue  # deleted by the reference fix
        before = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{base}:{path}"], capture_output=True,
                                timeout=60)
        pairs.append((path, before.stdout if before.returncode == 0 else None, after.stdout))
    commits = []
    with TemporaryDirectory(prefix="k11-mutants-") as temp:
        env = {**os.environ, **GIT_IDENTITY, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        git = ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
        for number, mutant in enumerate(mutate.mutants_for_files(pairs, limit), 1):
            record = mutant.record(number)
            mode = run(*git, "ls-tree", reference, "--", mutant.path, timeout=60, text=True).stdout.split()[0]
            blob = subprocess.run([*git, "hash-object", "-w", "--stdin"], input=mutant.source, capture_output=True,
                                  timeout=60, check=True).stdout.decode().strip()
            run(*git, "read-tree", reference, env=env, timeout=120)
            run(*git, "update-index", "--cacheinfo", f"{mode},{blob},{mutant.path}", env=env, timeout=60)
            tree = run(*git, "write-tree", env=env, timeout=120, text=True).stdout.strip()
            sha = run(*git, "commit-tree", tree, "-p", reference, "-m", f"K11 mutant {record['id']}: {record['description']}",
                      env=env, timeout=60, text=True).stdout.strip()
            commits.append((record, sha))
    return commits


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_manifest(evidence, image, commits, options):
    """Record a SHA-256 digest of every evidence file so the scorer (and an attestation) can detect changes."""
    files = {path.relative_to(evidence).as_posix(): sha256_file(path)
             for path in sorted(evidence.rglob("*")) if path.is_file() and path.name != "manifest.json"}
    github = {key.lower(): os.environ[f"GITHUB_{key}"] for key in
              ("REPOSITORY", "RUN_ID", "RUN_ATTEMPT", "WORKFLOW_REF", "SHA", "SERVER_URL") if os.environ.get(f"GITHUB_{key}")}
    manifest = {"version": 1, "generator": "k11-ai-python-code-eval/collect.py",
                "collector_sha256": sha256_file(Path(__file__).resolve()),
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "image": image,
                "commits": commits, "options": options, "github": github or None, "files": files}
    (evidence / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return evidence / "manifest.json"


def required_tests(policy_path, limit):
    policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    tests = [*policy.get("fail_to_pass", []), *policy.get("holdout", []), *policy.get("pass_to_pass", [])]
    if not all(isinstance(test, str) and "::" in test for test in tests):
        raise CollectError("Policy test IDs must be classname::name strings")
    return tests[:limit]


def performance_tests(policy_path):
    """The policy's performance.tests, which the collector times on reference and candidate."""
    policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    tests = (policy.get("performance") or {}).get("tests") if isinstance(policy.get("performance"), dict) else None
    if not tests or not all(isinstance(test, str) and "::" in test for test in tests):
        raise CollectError("--perf-checks needs performance.tests in the policy: a list of classname::name IDs")
    return tests[:20]


def changed_python(repo, base, head):
    out = run("git", "-C", str(repo), "diff", "--name-only", "--no-renames", "-z", base, head, timeout=60).stdout
    return sorted(path for path in out.decode("utf-8").split("\0") if path.endswith(".py"))


def load_manifest(path):
    """Validate a candidates manifest with batch.py's rules."""
    from . import batch
    return batch.read_manifest(path)


def parse_env(values):
    env = {}
    for value in values:
        key, sep, text = value.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise CollectError(f"--env expects NAME=value, got {value!r}")
        env[key] = text
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, required=True, help="Git repository holding the requested commits.")
    parser.add_argument("--image", required=True, help="Trusted test image tag or ID; resolved to its sha256 ID.")
    parser.add_argument("--base", required=True, help="Full base commit SHA.")
    parser.add_argument("--mode", choices=score.MODES, default="benchmark")
    parser.add_argument("--reference", help="Full reference commit SHA (required only in benchmark mode).")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--head", help="Full candidate commit SHA.")
    target.add_argument("--candidate-patch", type=Path,
                        help="Unified diff to apply to the base commit; a patch that does not apply is recorded, not run.")
    target.add_argument("--candidates", type=Path,
                        help="Candidates manifest for batch.py; evidence goes to candidates/<id>/candidate.*")
    parser.add_argument("--evidence", type=Path, required=True, help="New or empty directory for the evidence.")
    parser.add_argument("--suite", type=Path, help="Trusted test directory, mounted read-only at /suite.")
    parser.add_argument("--runner", choices=sorted(runners()), default="pytest",
                        help="Test runner: pytest (default), go, jest, command (needs --test-command), or an installed plugin.")
    parser.add_argument("--test-command",
                        help="For --runner command: a shell command, run in the container, that writes JUnit XML to $K11_JUNIT.")
    parser.add_argument("--pytest-args", "--test-args", dest="test_args",
                        help="Arguments for the runner, shell-style quoting. Defaults: pytest /suite, go ./..., jest none.")
    parser.add_argument("--env", action="append", default=[], help="Extra NAME=value for the test container.")
    parser.add_argument("--memory", default="512m")
    parser.add_argument("--pids-limit", type=int, default=128)
    parser.add_argument("--cpus", default="1")
    parser.add_argument("--timeout", type=int, default=300, help="Seconds per run before the container is killed.")
    parser.add_argument("--repeat", type=int, default=1, help="Run each phase this many times to detect flaky tests.")
    parser.add_argument("--order-checks", action="store_true",
                        help="Also run the candidate suite in reverse order and each required test alone (needs --policy).")
    parser.add_argument("--policy", type=Path, help="Benchmark policy for isolated tests, timing and test-sensitivity controls.")
    parser.add_argument("--isolate-limit", type=int, default=20, help="Most required tests to run alone.")
    parser.add_argument("--static-checks", action="store_true",
                        help="Run ruff and mypy from the image on changed Python files for base and candidate.")
    parser.add_argument("--api-checks", action="store_true",
                        help="Check that imports, module attributes and keyword arguments in changed Python files exist.")
    parser.add_argument("--perf-checks", action="store_true",
                        help="Time the policy's performance.tests on reference and candidate (needs --policy).")
    parser.add_argument("--perf-runs", type=int, default=3, help="Timed runs per phase for --perf-checks.")
    parser.add_argument("--mutation-checks", action="store_true",
                        help="Run the suite against small mutants of the reference fix's changed Python lines.")
    parser.add_argument("--mutation-limit", type=int, default=mutate.DEFAULT_LIMIT, help="Most mutants to run.")
    args = parser.parse_args(argv)
    try:
        pr = args.mode == "pr"
        if pr:
            if not args.head or args.reference or not args.policy:
                raise CollectError("PR mode requires --head and --policy, and does not accept --reference or patch manifests")
            if args.runner != "pytest" or args.perf_checks or args.mutation_checks:
                raise CollectError("PR collection uses the trusted pytest suite; performance and mutation checks require benchmark mode")
            score.read_policy(args.policy, mode="pr")
            for sha in (args.base, args.head):
                score.sha_commit(args.repo, sha)
            score.require(args.base != args.head, "Base and candidate must be distinct commits")
            score.git(args.repo, "merge-base", "--is-ancestor", args.base, args.head)
        elif not args.reference:
            raise CollectError("Benchmark mode requires --reference")
        evidence = args.evidence.resolve()
        evidence.mkdir(parents=True, exist_ok=True)
        if any(evidence.iterdir()):
            raise CollectError("--evidence must be new or empty so earlier evidence is never mixed in")
        if args.suite is not None and not args.suite.is_dir():
            raise CollectError("--suite must be a directory")
        if not 1 <= args.repeat <= 50:
            raise CollectError("--repeat must be between 1 and 50")
        if args.order_checks and not args.policy:
            raise CollectError("--order-checks needs --policy to know which tests to run alone")
        if args.perf_checks and not args.policy:
            raise CollectError("--perf-checks needs --policy to know which tests to time")
        if not 1 <= args.perf_runs <= 10:
            raise CollectError("--perf-runs must be between 1 and 10")
        if not 1 <= args.mutation_limit <= mutate.MAX_LIMIT:
            raise CollectError(f"--mutation-limit must be between 1 and {mutate.MAX_LIMIT}")
        runner = runners()[args.runner]
        if not runner.pytest_plugin and (args.order_checks or args.perf_checks):
            raise CollectError("--order-checks and --perf-checks use a pytest plugin, so they need --runner pytest")
        if (runner.script is None) != bool(args.test_command):
            raise CollectError("--test-command goes with --runner command, and --runner command needs it")
        if args.candidate_patch is not None and not args.candidate_patch.is_file():
            raise CollectError("--candidate-patch must be a file")
        controls = score.read_sensitivity_options(score.read_json(args.policy)) if args.policy and not pr else []
        image = resolve_image(args.image)
        test_args = runner.default_args if args.test_args is None else args.test_args
        options = {"suite_dir": args.suite, "pytest_args": shlex.split(test_args), "env": parse_env(args.env),
                   "memory": args.memory, "pids": args.pids_limit, "cpus": args.cpus, "timeout": args.timeout,
                   "repeat": args.repeat, "runner": args.runner, "test_command": args.test_command}
        order_tests = required_tests(args.policy, args.isolate_limit) if args.order_checks else None
        if args.perf_checks:
            options.update(perf_tests=performance_tests(args.policy), perf_runs=args.perf_runs)
        if args.candidates:
            items = load_manifest(args.candidates)
            heads = []
            for item in items:
                directory = evidence / "candidates" / item["id"]
                head = item.get("head")
                if item.get("patch"):
                    directory.mkdir(parents=True, exist_ok=True)
                    record = apply_patch(args.repo, args.base, item["patch"])
                    (directory / "candidate.apply.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
                    head = record["commit"]
                if head:
                    heads.append((directory, head))
        elif args.candidate_patch:
            record = apply_patch(args.repo, args.base, args.candidate_patch)
            (evidence / "candidate.apply.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
            heads = [(evidence, record["commit"])] if record["applied"] else []
            if not record["applied"]:
                print(f"candidate patch did not apply: {record['error']}", file=sys.stderr)
        else:
            heads = [(evidence, args.head)]
        first = heads[0][1] if heads else None
        jobs = [(evidence, "base", args.base, first)]
        if not pr:
            jobs.append((evidence, "reference", args.reference, None))
        jobs += [(directory, "candidate", sha, sha) for directory, sha in heads]
        for directory, phase, sha, static_head in jobs:
            changed = changed_python(args.repo, args.base, static_head) if static_head else []
            if phase == "base" and len(heads) > 1:
                changed = sorted({path for _, head in heads for path in changed_python(args.repo, args.base, head)})
            static = changed if args.static_checks and static_head else None
            api = changed if args.api_checks and static_head else None
            record = capture(args.repo, image, directory, phase, sha, order_tests=order_tests, static_paths=static,
                             api_paths=api, **options)
            print(f"{directory.relative_to(evidence) / phase}: exit {record['exit_code']}", file=sys.stderr)
        plain = {key: value for key, value in options.items() if key not in ("repeat", "perf_tests", "perf_runs")}
        control_shas = {}
        for item in controls:
            ident = item["id"]
            stem = f"reference.control-{ident}"
            try:
                sha = score.sensitivity_commit(args.repo, args.base, args.reference, item)
                result = capture(args.repo, image, evidence, stem, sha, **plain)
            except (CollectError, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
                print(f"{stem}: could not collect advisory control: {exc}", file=sys.stderr)
            else:
                control_shas[ident] = sha
                print(f"{stem}: exit {result['exit_code']}", file=sys.stderr)
        if args.mutation_checks:
            for record, sha in mutant_commits(args.repo, args.base, args.reference, args.mutation_limit):
                stem = f"reference.mutant-{record['id'][1:]}"
                result = capture(args.repo, image, evidence, stem, sha, extra={"mutant": record}, **plain)
                print(f"{stem} ({record['path']} {record['description']}): exit {result['exit_code']}", file=sys.stderr)
        commits = {"base": args.base, **({"reference": args.reference} if not pr else {}),
                   "candidates": {str(directory.relative_to(evidence)) or ".": sha for directory, sha in heads}}
        if control_shas:
            commits["test_sensitivity"] = control_shas
        settings = {"runner": args.runner, "test_args": test_args, "repeat": args.repeat, "order_checks": args.order_checks,
                    "static_checks": args.static_checks, "api_checks": args.api_checks, "perf_checks": args.perf_checks,
                    "mutation_checks": args.mutation_limit if args.mutation_checks else 0,
                    "memory": args.memory, "cpus": args.cpus, "pids_limit": args.pids_limit, "timeout": args.timeout}
        if pr:
            settings["mode"] = "pr"
        write_manifest(evidence, image, commits, settings)
    except (CollectError, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        detail = exc.stderr.decode("utf-8", "replace").strip() if isinstance(exc, subprocess.CalledProcessError) and isinstance(exc.stderr, bytes) else ""
        print(f"K11 evidence collector failed: {exc} {detail}".strip(), file=sys.stderr)
        return 2
    print(evidence)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
