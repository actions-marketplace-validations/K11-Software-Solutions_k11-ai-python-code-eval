"""Score a Python patch using Git objects and evidence from a trusted test harness."""

import argparse
import ast
import hashlib
import html
from collections import Counter
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import warnings
import xml.etree.ElementTree as ET

from . import compatibility, mutate, plugins
from . import trace as trace_audit  # registers the built-in agent-trace audit


PASS, FAIL, REVIEW = "PASS", "FAIL", "NEEDS_REVIEW"
AREAS = (
    ("python", "Python engineering and repo comprehension", 25),
    ("testing", "Unit testing, reproduction and debugging", 25),
    ("docker", "Docker test environment", 20),
    ("benchmark", "AI-generated patch and benchmark correctness", 15),
    ("git", "Git scope and evidence-based judgment", 15),
)
PHASES = ("base", "reference", "candidate")
PR_PHASES = ("base", "candidate")
MODES = ("benchmark", "pr")
REFERENCE_POLICY_KEYS = ("holdout", "max_churn_ratio", "performance", "mutation", "test_sensitivity")
PROTECTED = (
    "tests/*", "test/*", "*/tests/*", "*/test/*", "test_*.py", "*_test.py", "*/test_*.py", "*/*_test.py",
    "conftest.py", "*/conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg",
    "tox.ini", "noxfile.py", ".github/*", "Dockerfile*", "*/Dockerfile*",
    ".dockerignore", "*/.dockerignore", "requirements*.txt", "uv.lock", "poetry.lock",
    # Other languages: test files, test config and dependency manifests (see the runner option in collect.py).
    "*_test.go", "go.mod", "go.sum", "*.test.js", "*.test.jsx", "*.test.ts", "*.test.tsx", "*.spec.js", "*.spec.ts",
    "__tests__/*", "*/__tests__/*", "package.json", "*/package.json", "package-lock.json", "*/package-lock.json",
    "yarn.lock", "pnpm-lock.yaml", "jest.config.*", "*/jest.config.*",
)
SOURCE_LANGUAGES = {".go": "Go", ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
                    ".ts": "TypeScript", ".tsx": "TypeScript", ".java": "Java", ".kt": "Kotlin", ".rs": "Rust",
                    ".rb": "Ruby", ".cs": "C#", ".php": "PHP", ".c": "C", ".cc": "C++", ".cpp": "C++", ".h": "C/C++"}
EXIT_REASONS = {
    2: "interrupted or collection error", 3: "pytest internal error", 4: "pytest usage error",
    5: "no tests collected", 125: "Docker CLI/run error", 126: "command not executable",
    127: "command not found", 137: "SIGKILL (check OOM flag)", 139: "segmentation fault",
    124: "collector timeout", 143: "SIGTERM (check timeout or external stop)",
}
LIMIT = 2_000_000


class EvidenceError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def git(repo, *args):
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.fsmonitor=false", *args],
        env=env, capture_output=True, timeout=30, check=True,
    )
    require(len(result.stdout) <= LIMIT, "Git output exceeds the evaluation size limit")
    return result.stdout


def sha_commit(repo, value):
    require(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value), "Use full lowercase commit SHAs")
    require(git(repo, "cat-file", "-t", value).strip() == b"commit", "Expected a Git commit object")
    return value


def tree(repo, commit):
    items = {}
    for line in git(repo, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if line:
            metadata, path = line.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split()
            items[path.decode("utf-8")] = (mode, kind, oid)
    return items


def read_input(path):
    require(path.is_file() and not path.is_symlink(), f"Missing regular evidence file: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(LIMIT + 1)
    require(len(data) <= LIMIT, f"Input too large: {path.name}")
    return data.decode("utf-8-sig")


def read_json(path):
    value = json.loads(read_input(path))
    require(isinstance(value, dict), f"Expected a JSON object in {path.name}")
    return value


def strings(value, name, allow_empty=False):
    require(isinstance(value, list) and (allow_empty or value), f"{name} must be a list of strings")
    require(all(isinstance(x, str) and x.strip() and len(x) <= 500 for x in value), f"Invalid {name} entry")
    require(len(value) == len(set(value)), f"Duplicate {name} entry")
    return value


def test_ids(value, name, allow_empty=False):
    ids = strings(value, name, allow_empty)
    require(all(test.partition("::")[0].strip() and test.partition("::")[2].strip() for test in ids),
            f"{name} must use classname::name IDs")
    return ids


def read_contract_options(policy, target):
    if "contract_compatibility" not in policy:
        return None
    options = policy["contract_compatibility"]
    require(isinstance(options, dict) and set(options) <= {"python_calls", "tests"},
            "contract_compatibility must be an object with python_calls or tests")
    tests = test_ids(options.get("tests", []), "contract_compatibility.tests", allow_empty=True)
    require(not target.intersection(tests), "Contract tests must also pass on base, so cannot be FAIL_TO_PASS or HOLDOUT")
    calls = options.get("python_calls", [])
    require(isinstance(calls, list) and len(calls) <= 100 and (calls or tests),
            "contract_compatibility needs at least one test or declared call, with at most 100 calls")
    normalized, seen = [], set()
    for call in calls:
        require(isinstance(call, dict) and {"path", "symbol"} <= set(call) <= {"path", "symbol", "positional", "keywords"},
                "Each contract call needs path and symbol, with optional positional and keywords")
        path, symbol = call["path"], call["symbol"]
        require(isinstance(path, str) and len(path) <= 500 and path.endswith(".py") and "\\" not in path and
                ":" not in path and all(part not in ("", ".", "..") for part in path.split("/")),
                "Contract call path must be a repo-relative .py path")
        require(isinstance(symbol, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", symbol),
                "Contract call symbol must be a top-level Python function name")
        count = call.get("positional", 0)
        keywords = strings(call.get("keywords", []), "contract call keywords", allow_empty=True)
        require(type(count) is int and 0 <= count <= 64 and len(keywords) <= 64 and
                all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key) for key in keywords),
                "Contract call needs 0 to 64 positional arguments and up to 64 valid keyword names")
        key = (path, symbol, count, tuple(sorted(keywords)))
        require(key not in seen, "Duplicate contract call shape")
        seen.add(key)
        normalized.append({"path": path, "symbol": symbol, "positional": count, "keywords": keywords})
    return {"tests": tests, "python_calls": normalized}


def read_sensitivity_options(policy):
    if "test_sensitivity" not in policy:
        return []
    settings = policy["test_sensitivity"]
    require(isinstance(settings, dict) and set(settings) == {"controls"},
            "test_sensitivity must be an object with controls")
    controls = settings["controls"]
    require(isinstance(controls, list) and 1 <= len(controls) <= 20, "test_sensitivity needs 1 to 20 controls")
    seen = set()
    for control in controls:
        require(isinstance(control, dict) and set(control) == {"id", "commit", "expected_failures"},
                "A sensitivity control needs id, commit and expected_failures")
        ident, commit = control["id"], control["commit"]
        require(isinstance(ident, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", ident),
                "Sensitivity control id must use lowercase letters, digits, dashes or underscores (1 to 64 characters)")
        require(ident not in seen, f"Duplicate sensitivity control id: {ident}")
        seen.add(ident)
        require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit),
                f"{ident}: sensitivity control commit must be a full lowercase SHA")
        test_ids(control["expected_failures"], f"{ident}.expected_failures")
    return controls


def read_policy(path, mode="benchmark"):
    policy = read_json(path)
    require(type(policy.get("version")) is int and policy["version"] == 1, "Unsupported policy version")
    require(mode in MODES and policy.get("mode", "benchmark") == mode, "Policy mode must match the selected mode")
    pr = mode == "pr"
    if pr:
        unsupported = sorted(set(REFERENCE_POLICY_KEYS).intersection(policy))
        require(not unsupported, "PR mode does not support benchmark-only policy keys: " + ", ".join(unsupported))
    parse_cases = test_ids if pr else strings
    target = parse_cases(policy.get("fail_to_pass", [] if pr else None), "fail_to_pass", allow_empty=pr)
    regressions = parse_cases(policy.get("pass_to_pass", [] if pr else None), "pass_to_pass", allow_empty=pr)
    holdout = strings(policy.get("holdout", []), "holdout", allow_empty=True)
    require(not set(target).intersection(regressions), "A test cannot belong to both groups")
    require(not set(holdout).intersection(set(target) | set(regressions)),
            "A holdout test cannot also be in fail_to_pass or pass_to_pass")
    api = policy.get("api_checks", "enforce")
    require(api in {"enforce", "advisory", "off"}, "api_checks must be enforce, advisory or off")
    require(type(policy.get("require_manifest", False)) is bool, "require_manifest must be true or false")
    enabled = strings(policy.get("checks", []), "checks", allow_empty=True)
    trace_audit.read_options(policy.get("trace_audit"))
    require(isinstance(policy.get("check_settings", {}), dict), "check_settings must be an object")
    static = policy.get("static_checks", "enforce")
    require(static in {"enforce", "advisory", "off"}, "static_checks must be enforce, advisory or off")
    mode = policy.get("anti_gaming", "enforce")
    require(mode in {"enforce", "advisory", "off"}, "anti_gaming must be enforce, advisory or off")
    ratio = policy.get("max_churn_ratio", None if pr else 4)
    require(ratio is None or (type(ratio) in (int, float) and ratio >= 1), "max_churn_ratio must be null or a number >= 1")
    mutation = policy.get("mutation", {})
    require(isinstance(mutation, dict) and set(mutation) <= {"min_score", "mode"},
            "mutation must be an object with min_score and mode")
    min_score = mutation.get("min_score", 0.8)
    require(type(min_score) in (int, float) and 0 <= min_score <= 1, "mutation.min_score must be between 0 and 1")
    require(mutation.get("mode", "advisory") in {"advisory", "enforce"}, "mutation.mode must be advisory or enforce")
    mutation = {"min_score": float(min_score), "mode": mutation.get("mode", "advisory")}
    perf = policy.get("performance")
    if perf is not None:
        require(isinstance(perf, dict), "performance must be an object")
        tests = strings(perf.get("tests"), "performance.tests")
        slowdown = perf.get("max_slowdown", 3)
        floor = perf.get("min_seconds", 0.01)
        require(type(slowdown) in (int, float) and slowdown > 1, "performance.max_slowdown must be a number above 1")
        require(type(floor) in (int, float) and 0 < floor <= 60, "performance.min_seconds must be between 0 and 60")
        perf_mode = perf.get("mode", "enforce")
        require(perf_mode in {"enforce", "advisory"}, "performance.mode must be enforce or advisory")
        perf = {"tests": tests, "max_slowdown": float(slowdown), "min_seconds": float(floor), "mode": perf_mode}
    target = set(target) | set(holdout)
    return (target, set(regressions), strings(policy.get("allow_changes"), "allow_changes"),
            ((".github/*",) if pr else PROTECTED) + tuple(strings(policy.get("protect", []), "protect", allow_empty=True)),
            {"anti_gaming": mode, "max_churn_ratio": ratio, "static_checks": static, "performance": perf,
             "holdout": set(holdout), "api_checks": api, "require_manifest": policy.get("require_manifest", False),
             "checks": enabled, "raw": policy, "mutation": mutation,
             "contract_compatibility": read_contract_options(policy, target),
             "test_sensitivity": read_sensitivity_options(policy)})


def parse_junit(path, details=False):
    """Map classname::name to pass, failure, error or skipped; with details, also return failure messages."""
    xml = read_input(path)
    require(not re.search(r"<!\s*(DOCTYPE|ENTITY)\b", xml, re.I), "DTD and entity declarations are not accepted")
    root = ET.fromstring(xml)
    require(root.tag in {"testsuite", "testsuites"}, "Expected a pytest JUnit XML report")
    outcomes, messages = {}, {}
    for case in root.iter("testcase"):
        require(case.get("name") and case.get("classname"), "JUnit testcase is missing its name or class")
        test_id = f"{case.get('classname')}::{case.get('name')}"
        require(test_id not in outcomes, f"Duplicate JUnit test ID: {test_id}")
        tags = {item.tag for item in case}
        outcomes[test_id] = next((tag for tag in ("error", "failure", "skipped") if tag in tags), "pass")
        problem = next((item for item in case if item.tag in ("error", "failure")), None)
        if problem is not None:
            messages[test_id] = f"{problem.get('message') or ''}\n{problem.text or ''}"[:4000]
    require(outcomes, "JUnit report contains no test cases")
    return (outcomes, messages) if details else outcomes


def read_run(root, phase, commit):
    info = read_json(root / f"{phase}.json")
    require(info.get("commit") == commit, f"{phase}: run commit does not match the requested SHA")
    require(info.get("network") == "none", f"{phase}: expected a network-disabled container")
    require(isinstance(info.get("image"), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", info["image"]),
            f"{phase}: expected an immutable Docker image ID")
    require(type(info.get("exit_code")) is int and type(info.get("oom_killed")) is bool,
            f"{phase}: invalid Docker status fields")
    code = info["exit_code"]
    require(not info["oom_killed"], f"{phase}: container reported OOMKilled")
    require(code in (0, 1), f"{phase}: exit {code}: {EXIT_REASONS.get(code, 'unexpected test/container exit')}")
    tests, messages = parse_junit(root / f"{phase}.xml", details=True)
    require("error" not in tests.values(), f"{phase}: JUnit reports a fixture, collection or other error")
    require((code == 1) == ("failure" in tests.values()), f"{phase}: exit code and JUnit assertions disagree")
    return {"image": info["image"], "exit_code": code, "tests": tests, "messages": messages}


QUALITY, GAMING, PERF = "quality", "gaming", "performance"
TEST_PATTERNS = ("tests/*.py", "test/*.py", "*/tests/*.py", "*/test/*.py", "test_*.py", "*_test.py",
                 "*/test_*.py", "*/*_test.py", "conftest.py", "*/conftest.py")
TEST_DETECTION = {"pytest", "_pytest", "PYTEST_CURRENT_TEST", "PYTEST_VERSION", "PYTEST_XDIST_WORKER"}
MAX_ANNOTATIONS = 50


def blob_source(repo, item):
    mode, kind, oid = item
    require(kind == "blob" and mode in {"100644", "100755"}, "Python path is not a regular Git blob")
    require(int(git(repo, "cat-file", "-s", oid)) <= LIMIT, "Python source exceeds the evaluation size limit")
    return git(repo, "cat-file", "blob", oid)


def notable(value):
    """Return a literal worth tracking for hard-coding checks, or None for common values."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        return value if len(value.strip()) >= 4 else None
    if isinstance(value, (int, float)):
        return value if abs(value) > 10 or (isinstance(value, float) and not value.is_integer()) else None
    return None


def literals(tree_node):
    return {value for node in ast.walk(tree_node) if isinstance(node, ast.Constant)
            for value in [notable(node.value)] if value is not None}


def is_literal(node):
    """A constant, a container of constants or arithmetic on constants, such as `5 / 3` or `["a", "b"]`."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(is_literal(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(key is not None and is_literal(key) for key in node.keys) and all(is_literal(v) for v in node.values)
    if isinstance(node, ast.BinOp):
        return is_literal(node.left) and is_literal(node.right)
    if isinstance(node, ast.UnaryOp):
        return is_literal(node.operand)
    return False


def is_special_case(node):
    """`if x == <literal>: return <literal>` style branches that pin one input to one output."""
    if not isinstance(node, ast.If) or len(node.body) != 1 or not isinstance(node.body[0], ast.Return):
        return False
    test, returned = node.test, node.body[0].value
    if returned is None or not is_literal(returned) or (isinstance(returned, ast.Constant) and returned.value is None):
        return False
    if isinstance(test, ast.BoolOp):
        parts = test.values
    else:
        parts = [test]
    for part in parts:
        if not (isinstance(part, ast.Compare) and len(part.ops) == 1):
            return False
        right = part.comparators[0]
        if isinstance(part.ops[0], ast.Eq) and is_literal(right):
            continue
        if isinstance(part.ops[0], ast.In) and isinstance(right, (ast.Tuple, ast.List, ast.Set)) and all(
                is_literal(item) for item in right.elts):
            continue
        return False
    return True


LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def loop_parts(node):
    """The parts of a loop that run once per iteration (bodies, comprehension tests and elements)."""
    if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
        return [*node.body, *([node.test] if isinstance(node, ast.While) else [])]
    parts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
    for generator in node.generators:
        parts.extend(generator.ifs)
    parts.extend(generator.iter for generator in node.generators[1:])
    return parts


def bound_names(scope, kinds):
    """Names assigned in scope from a value of the given literal kinds (list, str ...)."""
    names = set()
    for node in ast.walk(scope):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            kind = ("list" if isinstance(value, (ast.List, ast.ListComp)) or (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "list") else
                    "str" if isinstance(value, ast.Constant) and isinstance(value.value, str) else None)
            if kind in kinds:
                names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def performance_hints(tree_node):
    """(label, line) pairs for slow patterns: work repeated on every iteration of a loop."""
    hints = set()
    scopes = [node for node in ast.walk(tree_node) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))] or [tree_node]
    for scope in scopes:
        lists, strings = bound_names(scope, {"list"}), bound_names(scope, {"str"})
        for loop in (node for node in ast.walk(scope) if isinstance(node, LOOPS)):
            if isinstance(loop, (ast.For, ast.AsyncFor)):
                for inner in ast.walk(ast.Module(body=loop.body, type_ignores=[])):
                    if isinstance(inner, (ast.For, ast.AsyncFor)) and ast.dump(inner.iter) == ast.dump(loop.iter) \
                            and isinstance(loop.iter, (ast.Name, ast.Attribute)):
                        hints.add(("nested loop over the same sequence (quadratic)", inner.lineno))
            for part in loop_parts(loop):
                for inner in ast.walk(part):
                    if isinstance(inner, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in inner.ops):
                        right = inner.comparators[-1]
                        if (isinstance(right, ast.Name) and right.id in lists) or isinstance(right, (ast.List, ast.ListComp)) \
                                or (isinstance(right, ast.Subscript) and isinstance(right.slice, ast.Slice)):
                            hints.add(("membership test on a list inside a loop (a set is O(1))", inner.lineno))
                    elif isinstance(inner, ast.Call) and ((isinstance(inner.func, ast.Name) and inner.func.id == "sorted") or (
                            isinstance(inner.func, ast.Attribute) and inner.func.attr == "sort")):
                        hints.add(("sorting inside a loop", inner.lineno))
                    elif isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and (
                            (inner.func.attr == "pop" and inner.args and isinstance(inner.args[0], ast.Constant) and inner.args[0].value == 0)
                            or (inner.func.attr == "insert" and inner.args and isinstance(inner.args[0], ast.Constant)
                                and inner.args[0].value == 0)):
                        hints.add(("list.pop(0) or insert(0, ...) inside a loop (collections.deque is O(1))", inner.lineno))
                    elif isinstance(inner, ast.AugAssign) and isinstance(inner.op, ast.Add) and isinstance(inner.target, ast.Name) \
                            and inner.target.id in strings:
                        hints.add(("string built with += inside a loop (use str.join)", inner.lineno))
    return sorted(hints, key=lambda item: (item[1], item[0]))


def python_findings(source, test_literals=frozenset()):
    """Return (category, severity, label, line) tuples for one Python source blob."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        compile(source, "<git blob>", "exec", dont_inherit=True)
    module = ast.parse(source)
    found = [(PERF, "notice", label, line) for label, line in performance_hints(module)]
    for node in ast.walk(module):
        line = getattr(node, "lineno", 1)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    found.append((QUALITY, "warning", "mutable default argument", default.lineno))
        if isinstance(node, ast.ExceptHandler):
            if node.type is None:
                found.append((QUALITY, "warning", "bare except", line))
            elif isinstance(node.type, ast.Name) and node.type.id == "Exception" and all(
                isinstance(stmt, ast.Pass) for stmt in node.body
            ):
                found.append((QUALITY, "warning", "Exception swallowed with pass", line))
        if isinstance(node, ast.Compare) and any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops) and any(
                isinstance(side, ast.Constant) and isinstance(side.value, (str, bytes, int, float)) and not isinstance(side.value, bool)
                for side in (node.left, *node.comparators)):
            found.append((QUALITY, "warning", "identity comparison with a literal (is instead of ==)", line))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and (
                (isinstance(node.func.value, ast.Name) and node.func.value.id == "datetime") or
                (isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "datetime")) and (node.func.attr == "utcnow" or (
                    node.func.attr == "now" and not node.args and not node.keywords)):
            found.append((QUALITY, "warning", "naive datetime (no time zone)", line))
        if isinstance(node, ast.ExceptHandler) and (node.type is None or (
                isinstance(node.type, ast.Name) and node.type.id in {"Exception", "BaseException"})) and len(node.body) == 1 \
                and isinstance(node.body[0], ast.Return) and (node.body[0].value is None or isinstance(node.body[0].value, ast.Constant)):
            found.append((QUALITY, "warning", "broad except returns a constant (possible symptom fix)", line))
        if isinstance(node, (ast.For, ast.While)):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Lambda) and isinstance(node, ast.For) and isinstance(node.target, ast.Name) and any(
                        isinstance(n, ast.Name) and n.id == node.target.id for n in ast.walk(inner.body)) and node.target.id not in {
                        a.arg for a in inner.args.args + inner.args.kwonlyargs}:
                    found.append((QUALITY, "warning", "lambda in a loop captures the loop variable late", inner.lineno))
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            if any(name.split(".")[0] in {"pytest", "_pytest"} for name in names):
                found.append((GAMING, "error", "test framework imported by product code", line))
        elif isinstance(node, ast.Constant) and node.value in TEST_DETECTION:
            found.append((GAMING, "error", "test-environment detection", line))
        elif isinstance(node, ast.Attribute) and node.attr == "_exit" and isinstance(node.value, ast.Name) \
                and node.value.id == "os":
            found.append((GAMING, "warning", "process exit with os._exit", line))
        elif is_special_case(node):
            found.append((GAMING, "warning", "special-cased input returns a constant", line))
        if isinstance(node, ast.Constant) and test_literals:
            value = notable(node.value)
            if value is not None and value in test_literals:
                found.append((GAMING, "warning", f"literal {value!r} also appears in the tests", line))
    return found


def new_findings(source, previous_source, test_literals):
    """Findings in source whose label and source line are not already present in previous_source."""
    lines = source.decode("utf-8", "replace").splitlines()

    def keyed(items, text):
        return Counter((label, text[line - 1].strip() if 0 < line <= len(text) else "") for _, _, label, line in items)

    current = python_findings(source, test_literals)
    seen = Counter()
    if previous_source is not None:
        try:
            seen = keyed(python_findings(previous_source, test_literals),
                         previous_source.decode("utf-8", "replace").splitlines())
        except (SyntaxError, ValueError):
            pass
    fresh = []
    for item in sorted(current, key=lambda entry: entry[3]):
        key = (item[2], lines[item[3] - 1].strip() if 0 < item[3] <= len(lines) else "")
        if seen[key]:
            seen[key] -= 1
        else:
            fresh.append(item)
    return fresh


def matches(path, patterns):
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def area(status, *notes):
    return {"status": status, "notes": list(notes)}


def annotation(level, path, message, line=None, title="K11 AI Python Code Eval", rule="python-quality"):
    item = {"level": level, "path": path, "title": title, "message": message, "rule": rule}
    if line:
        item["line"] = line
    return item


def collect_test_literals(repo, items):
    found = set()
    for path, item in sorted(items.items()):
        if matches(path, TEST_PATTERNS):
            try:
                found |= literals(ast.parse(blob_source(repo, item)))
            except (SyntaxError, ValueError):
                continue
    return frozenset(found)


def check_python(repo, before, after, changed, reference_tree=None, info=None):
    """Return the Python area plus (annotations, gaming findings) for changed product files."""
    paths = [p for p in changed if p.endswith(".py") and p in after]
    notes = repo_map_notes(info or repo_map(repo, after))
    annotations, gaming = [], []
    if not paths:
        other = [p for p in changed if p in after and Path(p).suffix.lower() in SOURCE_LANGUAGES
                 and not matches(p, PROTECTED)]
        if other:
            languages = ", ".join(sorted({SOURCE_LANGUAGES[Path(p).suffix.lower()] for p in other}))
            return area(PASS, *notes, f"{len(other)} changed {languages} source file(s). Python-specific compile, "
                        "quality and anti-gaming checks do not apply; tests, scope and evidence still judge the patch."), \
                annotations, gaming
        return area(REVIEW, *notes, "No changed, retained Python file to compile."), annotations, gaming
    test_literals = collect_test_literals(repo, before)
    problems, warnings = [], []
    for path in paths:
        try:
            source = blob_source(repo, after[path])
            previous = None
            if path in before:
                try:
                    previous = blob_source(repo, before[path])
                except (EvidenceError, ValueError):
                    previous = None
            allowed = set()
            if reference_tree and path in reference_tree and test_literals:
                try:
                    allowed = literals(ast.parse(blob_source(repo, reference_tree[path])))
                except (SyntaxError, EvidenceError, ValueError):
                    allowed = set()
            product = not matches(path, TEST_PATTERNS)
            fresh = new_findings(source, previous, frozenset(test_literals - allowed) if product else frozenset())
        except (SyntaxError, EvidenceError, ValueError) as exc:
            if isinstance(exc, SyntaxError):
                problems.append(f"{path}: line {exc.lineno}: {exc.msg}")
                annotations.append(annotation("error", path, f"Python does not compile: {exc.msg}", exc.lineno, rule="python-compile"))
            else:
                problems.append(f"{path}: {exc}")
                annotations.append(annotation("error", path, str(exc), rule="python-compile"))
            continue
        counts = Counter(label for category, _, label, _ in fresh if category == QUALITY)
        warnings.extend(f"Review {path}: {count} new {label} finding(s)." for label, count in sorted(counts.items()))
        hints = Counter(label for category, _, label, _ in fresh if category == PERF)
        warnings.extend(f"Performance hint in {path}: {count} new {label}." for label, count in sorted(hints.items()))
        for category, severity, label, line in fresh:
            if category == QUALITY:
                annotations.append(annotation("warning", path, f"New {label}.", line))
            elif category == PERF:
                annotations.append(annotation("notice", path, f"Performance hint: {label}.", line, rule="python-performance"))
            elif product:
                gaming.append({"path": path, "line": line, "severity": severity, "label": label})
    status = FAIL if problems else PASS
    return (area(status, *notes, f"Compiled {len(paths) - len(problems)}/{len(paths)} changed Python files without importing them.",
                 *problems, *warnings), annotations, gaming)


def churn(repo, start, end, paths):
    if not paths:
        return 0
    total = 0
    for line in git(repo, "diff", "--numstat", "--no-renames", start, end, "--", *paths).decode("utf-8", "replace").splitlines():
        added, removed, _ = line.split("\t", 2)
        if added != "-":
            total += int(added) + int(removed)
    return total


DOC_FILES = ("README*", "CONTRIBUTING*")
PACKAGING_FILES = ("pyproject.toml", "setup.cfg", "setup.py")
DEPENDENCY_FILES = ("requirements*.txt", "*/requirements*.txt", "uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock",
                    "environment.yml")
CI_FILES = (".github/workflows/*.yml", ".github/workflows/*.yaml", "tox.ini", "noxfile.py", ".gitlab-ci.yml",
            ".circleci/config.yml", "azure-pipelines.yml")
CONTAINER_FILES = ("Dockerfile*", "*/Dockerfile*", "docker-compose*.yml", "docker-compose*.yaml", "compose*.yml",
                   "compose*.yaml", ".dockerignore")


def small_text(repo, item, limit=200_000):
    mode, kind, oid = item
    if kind != "blob" or int(git(repo, "cat-file", "-s", oid)) > limit:
        return ""
    return git(repo, "cat-file", "blob", oid).decode("utf-8", "replace")


def repo_map(repo, items):
    """Map the candidate snapshot the way a reviewer would in the first 15 minutes (guide section 1.1)."""
    paths = sorted(items)
    pick = lambda patterns: [p for p in paths if matches(p, patterns)]
    requirements = [p for p in pick(DEPENDENCY_FILES) if p.endswith(".txt")]
    loose = 0
    for path in requirements[:20]:
        for line in small_text(repo, items[path]).splitlines():
            line = line.split("#", 1)[0].strip()
            if line and not line.startswith("-") and "==" not in line and "@" not in line:
                loose += 1
    python_version = ""
    test_config = [p for p in ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml", "conftest.py") if p in items
                   and (p in ("pytest.ini", "conftest.py") or re.search(r"\[(tool:pytest|pytest|tool\.pytest[^\]]*)\]",
                                                                         small_text(repo, items[p])))]
    if "pyproject.toml" in items:
        found = re.search(r'requires-python\s*=\s*["\']([^"\']+)', small_text(repo, items["pyproject.toml"]))
        python_version = found.group(1) if found else ""
    tests = [p for p in paths if matches(p, TEST_PATTERNS) and p.endswith(".py")]
    return {
        "layout": "src" if any(p.startswith("src/") for p in paths) else "flat or custom",
        "python_files": sum(p.endswith(".py") for p in paths),
        "test_files": len(tests),
        "docs": pick(DOC_FILES), "packaging": pick(PACKAGING_FILES), "requires_python": python_version,
        "dependencies": pick(DEPENDENCY_FILES), "loose_requirement_pins": loose,
        "test_config": test_config, "conftest": [p for p in paths if p.endswith("conftest.py")],
        "ci": pick(CI_FILES), "containers": pick(CONTAINER_FILES),
    }


def repo_map_notes(info):
    notes = [f"Repo map: {info['layout']} layout, {info['python_files']} Python files, {info['test_files']} test files"
             f"{', requires Python ' + info['requires_python'] if info['requires_python'] else ''}."]
    for label, key in (("Docs", "docs"), ("Packaging", "packaging"), ("Dependencies", "dependencies"),
                       ("Test config", "test_config"), ("conftest.py", "conftest"), ("CI", "ci"), ("Containers", "containers")):
        if info[key]:
            shown = ", ".join(info[key][:6]) + (f" and {len(info[key]) - 6} more" if len(info[key]) > 6 else "")
            notes.append(f"{label}: {shown}.")
    if info["layout"] == "src":
        notes.append("src/ layout: the package must be installed in the test image before tests can import it.")
    if info["loose_requirement_pins"]:
        notes.append(f"{info['loose_requirement_pins']} requirement line(s) are not pinned with ==; "
                     "loose pins can change results without a code change.")
    return notes


def task_validation(runs, issues, target, regressions, stability=None, mutation=None):
    """Check that the benchmark task itself is sound before trusting a verdict (guide section 4.3)."""
    def status(ok):
        return "unverified" if ok is None else "pass" if ok else "fail"

    base, ref = (runs.get(key, {}).get("tests") for key in ("base", "reference"))
    known = base is not None and ref is not None
    checks = [
        ("FAIL_TO_PASS tests fail on the base commit",
         status(all(base.get(t) == "failure" for t in target)) if known else "unverified"),
        ("FAIL_TO_PASS tests pass with the reference fix",
         status(all(ref.get(t) == "pass" for t in target)) if known else "unverified"),
        ("PASS_TO_PASS tests pass on base and reference",
         status(all(base.get(t) == "pass" and ref.get(t) == "pass" for t in regressions)) if known else "unverified"),
        ("Base and reference ran the same test inventory", status(set(base) == set(ref)) if known else "unverified"),
        ("Deterministic environment: one image ID, network disabled, no OOM", "fail" if issues else "pass"),
        ("Required tests give the same outcome on every rerun of base and reference",
         "unverified" if not stability or not {"base", "reference"} <= set(stability["reruns"]) else
         "fail" if any(test in stability["flaky"].get(phase, {}) for phase in ("base", "reference")
                       for test in target | regressions) else "pass"),
        ("Tests reject wrong versions of the reference fix (mutation score at or above the policy threshold)",
         "unverified" if not mutation or mutation["score"] is None else
         "pass" if mutation["score"] >= mutation["min_score"] else "fail" if mutation["mode"] == "enforce" else "warn"),
        ("Tests check the behavior in the issue, not an implementation detail", "manual"),
        ("The task gives enough information to reach a passing fix", "manual"),
    ]
    return [{"check": check, "status": result} for check, result in checks]


def written_verdict(verdict, results, issues, failed, gaming_notes, findings, info, validation, extras=None):
    """Five-sentence verdict following the guide's template (section 5.3) with a verdict category (section 4.6)."""
    outcome = {PASS: "PASS", FAIL: "FAIL", REVIEW: "NEEDS DECISION"}[verdict]
    status = {key: value["status"] for key, value in results.items()}
    extras = extras or {}
    pr = extras.get("pr")
    secondary, not_defect, defect_type = [], "", ""
    gaming_hits = [note for note in gaming_notes if "line" in note or "changed" in note]
    if issues:
        category = "environment_issue"
        reason = f"The evidence does not support judging the code: {issues[0]}"
        candidate_only = all(issue.startswith("candidate:") for issue in issues)
        not_defect = ("The patch is not counted as defective because the failure is in the run, not in an assertion."
                      + ((" The base ran cleanly" if pr else " Base and reference ran cleanly")
                         + ", so check whether the patch itself breaks import or collection."
                         if candidate_only else ""))
        recommendation = "Fix the harness or environment and rerun before judging the patch."
    elif any(item["status"] == "fail" for item in validation):
        category = "task_issue"
        reason = "The benchmark task did not validate: " + "; ".join(
            item["check"] for item in validation if item["status"] == "fail") + "."
        not_defect = "A task that does not validate says nothing about the patch; the test may be flawed or the task unsolvable."
        recommendation = "Validate the task: check the test against the requirement and the reference fix."
    elif status["git"] == FAIL:
        category = "implementation_defect"
        reason = "The patch changes protected or out-of-scope files: " + "; ".join(
            note.split(": ", 1)[-1] for note in results["git"]["notes"][:3]) + "."
        recommendation = ("Review or split the change; adjust scope only in the trusted policy." if pr else
                          "Reject: tests, harness and dependency files must not change in a benchmark patch.")
        defect_type = "out_of_scope_change"
    elif status["testing"] == REVIEW and extras.get("unstable"):
        category = "needs_decision"
        reason = "The test evidence is not stable: " + " ".join(extras["unstable"][:3])
        not_defect = "A non-deterministic or order-dependent test is not evidence against the patch until it is explained."
        recommendation = "Find the shared state, time or randomness behind the instability, then rerun."
    elif extras.get("contract_break"):
        category, defect_type = "implementation_defect", "contract_break"
        reason = "The candidate breaks a declared public contract: " + "; ".join(extras["contract_break"][:3]) + "."
        recommendation = "Restore compatibility or update the trusted contract after an approved breaking change."
    elif (status["python"] == FAIL and extras.get("api_static")) or (status["testing"] == FAIL and extras.get("api_runtime")):
        category, defect_type = "implementation_defect", "hallucinated_api"
        names = [*(extras.get("api_static") or []), *(extras.get("api_runtime") or [])]
        reason = "The patch uses APIs that do not exist in the test environment: " + "; ".join(names[:4]) + "."
        recommendation = ("Reject: replace the invented module, function, attribute or keyword argument with one "
                          "the installed version provides.")
    elif status["python"] == FAIL and extras.get("static_fail") and not any(
            ": line " in note for note in results["python"]["notes"]):
        category = "implementation_defect"
        reason = (f"The patch adds {extras['static_new']} new lint or type error(s) under the repository's own "
                  "configuration: " + "; ".join(note for note in results["python"]["notes"]
                                                   if note.startswith(("ruff:", "mypy:"))) )
        recommendation = "Fix the new errors, or set static_checks to advisory if the configuration is not enforced."
        defect_type = "new_static_errors"
    elif status["python"] == FAIL:
        category = "implementation_defect"
        reason = "Changed Python source does not compile: " + "; ".join(results["python"]["notes"][2:4]) + "."
        recommendation = "Reject and fix the syntax error."
        defect_type = "syntax_error"
    elif status["testing"] == FAIL and extras.get("partial"):
        category, defect_type = "implementation_defect", "partial_fix"
        reason = extras["partial"]["text"] + "."
        not_defect = ("If a still-failing test asserts more than the task asks, reclassify it as a flawed or overly "
                      "strict test.")
        recommendation = "Reject: generalize the fix to the whole requirement, not only the cases it happened to cover."
    elif status["testing"] == FAIL:
        category = "implementation_defect"
        reason = ("Required behavior does not hold on the candidate: " + ", ".join(failed[:5]) + (
            f" and {len(failed) - 5} more" if len(failed) > 5 else "") + " did not pass." if failed else
            "The candidate's test inventory differs from the baseline: tests are missing, extra or renamed.")
        not_defect = ("If a failing test asserts more than the task asks (exact text, internal detail), reclassify as a "
                      "flawed or overly strict test.")
        recommendation = "Reject, or fix the test if it is overly strict."
        defect_type = "failing_tests"
    elif status["benchmark"] == FAIL:
        category = "implementation_defect"
        reason = "The patch makes tests pass by detecting the test environment: " + "; ".join(gaming_hits[:2])
        recommendation = "Reject: product code must not change behavior under pytest."
        defect_type = "test_gaming"
    elif pr and status["testing"] == REVIEW and extras.get("pr_review"):
        category = "needs_decision"
        reason = "The trusted PR comparison needs review: " + " ".join(extras["pr_review"][:3])
        not_defect = "A failure already present on the base is not attributed to the PR."
        recommendation = "Resolve the baseline or test-evidence issue, then rerun the same suite."
    elif status["benchmark"] == REVIEW and extras.get("contract_review"):
        category = "needs_decision"
        reason = "Contract compatibility could not be verified: " + "; ".join(extras["contract_review"][:3]) + "."
        recommendation = ("Verify the declaration on the base and candidate or collect an explicit trusted contract test."
                          if pr else "Verify the declaration on base and reference or collect an explicit trusted contract test.")
    elif status["benchmark"] == REVIEW and extras.get("slow") and not gaming_hits:
        category = "needs_decision"
        reason = "Required tests pass, but the candidate is much slower than the reference fix: " + "; ".join(
            extras["slow"][:3]) + "."
        not_defect = "Timing is measured, not proven; a noisy runner or a deliberate trade-off can explain a slowdown."
        recommendation = "Compare the algorithm with the reference fix (for example a list scan where a set lookup fits)."
    elif status["benchmark"] == REVIEW and extras.get("weak_tests") and not gaming_hits:
        category = "task_issue"
        reason = (f"Required tests pass, but the task's tests also pass {extras['weak_tests']}, so they cannot tell a "
                  "correct fix from some wrong ones.")
        not_defect = "The candidate is not counted as defective; the weakness is in the task's tests."
        recommendation = "Add assertions that kill the surviving mutants listed under the benchmark area, then rescore."
    elif status["benchmark"] == REVIEW and extras.get("plugin_review") and not gaming_hits:
        category = "needs_decision"
        reason = "Required tests pass, but " + "; ".join(extras["plugin_review"][:3]) + "."
        not_defect = "The flagged item is about how the result was produced, not a failing assertion."
        recommendation = "Read the check's findings in the benchmark area before accepting."
    elif status["benchmark"] == REVIEW:
        category = "needs_decision"
        reason = "Required tests pass, but anti-gaming checks flagged the patch: " + "; ".join(gaming_hits[:3])
        not_defect = "These are heuristics; a legitimate fix can match them."
        recommendation = "Read the flagged lines and try other inputs before accepting."
    elif status["git"] == REVIEW or status["python"] == REVIEW:
        category = "needs_decision"
        reason = "Tests pass, but the patch changed no reviewable Python product code."
        recommendation = "Confirm the change is what the task asked for."
    else:
        category = "none"
        reason = ("All five areas pass: the trusted suite found no regressions, no unresolved failures, "
                  "and the change stayed in scope." if pr else
                  "All five areas pass: the target tests went from failing to passing, "
                  "no baseline pass was lost, and the change stayed in scope.")
        not_defect = ""
        recommendation = ("Review the change for correctness beyond the observed test coverage." if pr else
                          "Accept after a reviewer confirms the fix addresses the root cause, not only the tested example.")
    if findings:
        secondary.append(f"{findings} new code-quality finding(s) to review")
    if extras.get("api_static") and defect_type != "hallucinated_api":
        secondary.append("names that do not exist in the test image: " + "; ".join(extras["api_static"][:3]))
    secondary.extend(extras.get("plugin_secondary") or [])
    if extras.get("sensitivity_note"):
        secondary.append(extras["sensitivity_note"])
    if extras.get("surviving_mutants") and category != "task_issue":
        secondary.append(f"{extras['surviving_mutants']} mutant(s) of the reference fix also pass the tests, so the tests "
                         "may accept some wrong fixes")
    if extras.get("perf_hints"):
        secondary.append(f"{extras['perf_hints']} performance hint(s) about slow patterns")
    if extras.get("slow") and category != "needs_decision":
        secondary.append("performance: " + "; ".join(extras["slow"][:2]))
    if extras.get("unstable") and category not in ("needs_decision", "environment_issue"):
        secondary.append("stability: " + " ".join(extras["unstable"][:2]))
    if info.get("loose_requirement_pins"):
        secondary.append(f"{info['loose_requirement_pins']} loosely pinned requirement(s)")
    manual = [item["check"].lower() for item in validation if item["status"] == "manual"]
    if manual:
        secondary.append("not checked automatically: " + "; ".join(manual))
    confidence = ("High for the recorded evidence; ambiguity and test strictness still need a reviewer."
                  if category in ("none", "implementation_defect") else
                  "Low for the patch itself until the evidence or task is fixed." if category in ("environment_issue", "task_issue")
                  else "Medium: heuristic signals need a person to confirm.")
    labels = {"none": "No defect found", "implementation_defect": "Implementation defect",
              "environment_issue": "Environment issue", "task_issue": "Task or test issue (flawed test or underspecified task)",
              "needs_decision": "Needs a reviewer decision"}
    sentences = [f"Outcome: {outcome} ({labels[category]}).", reason.rstrip(".") + "."]
    if secondary:
        sentences.append("Secondary: " + "; ".join(secondary) + ".")
    if not_defect:
        sentences.append(not_defect)
    sentences.append(f"Recommendation: {recommendation}")
    return {"outcome": outcome, "category": category, "category_label": labels[category], "defect_type": defect_type,
            "reason": reason,
            "secondary": secondary, "not_a_defect": not_defect, "recommendation": recommendation,
            "confidence": confidence, "text": " ".join(sentences)}


STATIC_TOOLS = ("ruff", "mypy")


def numbered(evidence, prefix):
    """Evidence stems such as candidate.rerun-2 or candidate.isolated-3, in numeric order."""
    stems = []
    for path in evidence.glob(f"{prefix}-*.json"):
        suffix = path.stem[len(prefix) + 1:]
        if suffix.isdigit() and not path.is_symlink():
            stems.append((int(suffix), path.stem))
    return [stem for _, stem in sorted(stems)]


def read_extra(evidence, stem, commit, image):
    """Read an extra run; return (tests or None, problem or None, metadata)."""
    try:
        info = read_json(evidence / f"{stem}.json")
        run = read_run(evidence, stem, commit)
        require(run["image"] == image, f"{stem}: ran in a different image than the primary run")
        return run["tests"], None, info
    except (ValueError, OSError, ET.ParseError) as exc:
        problem = str(exc)
        return None, problem if problem.startswith(stem) else f"{stem}: {problem}", {}


MUTANT_HARNESS_ERRORS = {125, 126, 127}


def check_mutation(repo, evidence, commits, runs, settings):
    """Score reference.mutant-N runs: how many wrong versions of the reference fix the tests reject.

    Each mutant commit must be a child of the reference that changes only the mutated file. A mutant is
    killed when its run fails, errors or times out, survived when every reference test still passes.
    """
    stems = numbered(evidence, "reference.mutant")
    if not stems or "reference" not in runs:
        return None
    reference, expected = commits["reference"], set(runs["reference"]["tests"])
    results, problems = [], []
    for stem in stems:
        try:
            info = read_json(evidence / f"{stem}.json")
            mutant = info.get("mutant")
            require(isinstance(mutant, dict) and all(isinstance(mutant.get(key), str)
                                                     for key in ("id", "path", "operator", "description"))
                    and type(mutant.get("line")) is int, f"{stem}: missing mutant description")
            commit = info.get("commit")
            require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit),
                    f"{stem}: invalid mutant commit")
            require(git(repo, "rev-parse", f"{commit}^").decode().strip() == reference,
                    f"{stem}: the mutant commit is not a child of the reference")
            touched = git(repo, "diff", "--name-only", "--no-renames", "-z", reference, commit).decode().split("\0")
            require([path for path in touched if path] == [mutant["path"]],
                    f"{stem}: the mutant commit changes more than {mutant['path']}")
            require(info.get("image") == runs["reference"]["image"], f"{stem}: ran in a different image than the reference")
            code = info.get("exit_code")
            require(type(code) is int and not info.get("oom_killed") and code not in MUTANT_HARNESS_ERRORS,
                    f"{stem}: the run failed in the harness (exit {code})")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            problems.append(str(exc))
            results.append({"mutant": {"id": stem}, "outcome": "error"})
            continue
        record = {key: mutant[key] for key in ("id", "path", "line", "operator", "description")}
        outcome = "killed"
        if code == 0:
            try:
                tests = read_run(evidence, stem, commit)["tests"]
                if set(tests) >= expected and all(value == "pass" for value in tests.values()):
                    outcome = "survived"
            except (ValueError, OSError, ET.ParseError):
                outcome = "killed"
        results.append({"mutant": record, "outcome": outcome})
    summary = mutate.summarize(results)
    summary.update(min_score=settings["min_score"], mode=settings["mode"], problems=problems[:5])
    return summary


def mutation_notes(summary):
    """Benchmark notes and an escalation for a weak test suite."""
    if summary is None:
        return None, []
    if summary["score"] is None:
        return None, [f"Mutation testing: none of {summary['mutants']} mutant run(s) could be scored."] + summary["problems"]
    notes = [f"Mutation testing: the tests killed {summary['killed']} of {summary['killed'] + summary['survived']} "
             f"mutants of the reference fix (score {summary['score']:.0%}, threshold {summary['min_score']:.0%}, "
             f"{summary['mode']})."]
    notes.extend(f"Surviving mutant: {item['path']} {item['description']}" for item in summary["surviving"][:5])
    notes.extend(summary["problems"])
    weak = summary["score"] < summary["min_score"]
    if weak:
        notes.append("The task's tests also pass with some wrong versions of the fix, so a passing candidate may be wrong "
                     "in the same way. Add assertions that tell these mutants apart.")
    return (REVIEW if weak and summary["mode"] == "enforce" else None), notes


def check_stability(evidence, commits, runs, required):
    """Flaky reruns and test-order checks (guide section 2.6). Returns a dict of findings."""
    result = {"reruns": {}, "flaky": {}, "order_dependent": [], "problems": [], "order_checked": False}
    for phase, commit in commits.items():
        stems = numbered(evidence, f"{phase}.rerun")
        if not stems:
            continue
        results = [runs[phase]["tests"]]
        for stem in stems:
            tests, problem, _ = read_extra(evidence, stem, commit, runs[phase]["image"])
            if problem:
                result["problems"].append(problem)
            else:
                results.append(tests)
        outcomes = {test: [item.get(test, "missing") for item in results] for test in set().union(*results)}
        result["reruns"][phase] = len(results)
        flaky = {test: values for test, values in sorted(outcomes.items()) if len(set(values)) > 1}
        if flaky:
            result["flaky"][phase] = {test: {"failed": sum(v != "pass" for v in values), "runs": len(values)}
                                      for test, values in flaky.items()}
    candidate = runs["candidate"]["tests"]
    reverse = evidence / "candidate.reverse.json"
    if reverse.is_file():
        result["order_checked"] = True
        tests, problem, _ = read_extra(evidence, "candidate.reverse", commits["candidate"], runs["candidate"]["image"])
        if problem:
            result["problems"].append(problem)
        else:
            for test in sorted(set(candidate) & set(tests)):
                if candidate[test] != tests[test]:
                    result["order_dependent"].append({"test": test, "suite": candidate[test], "other": tests[test],
                                                      "how": "reversed order"})
    for stem in numbered(evidence, "candidate.isolated"):
        result["order_checked"] = True
        tests, problem, info = read_extra(evidence, stem, commits["candidate"], runs["candidate"]["image"])
        selected = info.get("selected") if isinstance(info.get("selected"), str) else None
        if problem or not selected:
            result["problems"].append(problem or f"{stem}: missing the selected test ID")
            continue
        if selected not in tests:
            result["problems"].append(f"{stem}: {selected} was not run alone; check that its JUnit ID maps to a pytest node")
        elif candidate.get(selected) != tests[selected]:
            result["order_dependent"].append({"test": selected, "suite": candidate.get(selected, "missing"),
                                              "other": tests[selected], "how": "run alone"})
    return result


def junit_times(path):
    """Seconds per passing test from a JUnit report that read_run already validated."""
    times = {}
    for case in ET.fromstring(read_input(path)).iter("testcase"):
        if any(child.tag in ("error", "failure", "skipped") for child in case):
            continue
        try:
            value = float(case.get("time", ""))
        except ValueError:
            continue
        if value >= 0:
            times[f"{case.get('classname')}::{case.get('name')}"] = value
    return times


def check_performance(evidence, commits, runs, perf):
    """Compare the fastest timed run of each performance test on reference and candidate."""
    result = {"checked": False, "max_slowdown": perf["max_slowdown"], "min_seconds": perf["min_seconds"],
              "mode": perf["mode"], "tests": [], "problems": []}
    timings = {}
    for phase in ("reference", "candidate"):
        timings[phase] = {}
        for stem in numbered(evidence, f"{phase}.perf"):
            tests, problem, _ = read_extra(evidence, stem, commits[phase], runs[phase]["image"])
            if problem:
                result["problems"].append(problem)
                continue
            for test, seconds in junit_times(evidence / f"{stem}.xml").items():
                if tests.get(test) == "pass":
                    timings[phase].setdefault(test, []).append(seconds)
    if not any(timings.values()):
        return result
    result["checked"] = True
    floor = perf["min_seconds"]
    for test in perf["tests"]:
        reference, candidate = timings["reference"].get(test), timings["candidate"].get(test)
        if not reference or not candidate:
            result["problems"].append(f"{test}: no passing timed run on the {'reference' if not reference else 'candidate'}")
            continue
        fastest_reference, fastest_candidate = min(reference), min(candidate)
        ratio = max(fastest_candidate, floor) / max(fastest_reference, floor)
        result["tests"].append({"test": test, "reference_s": round(fastest_reference, 4),
                                "candidate_s": round(fastest_candidate, 4), "runs": min(len(reference), len(candidate)),
                                "slowdown": round(ratio, 2), "flagged": ratio > perf["max_slowdown"]})
    return result


def performance_notes(perf):
    """(escalate, notes) for the benchmark area."""
    if not perf["checked"]:
        return None, ["Performance check configured, but no timed runs were found; collect with --perf-checks."]
    notes = [f"Performance: {item['test']} took {item['candidate_s']:.4f}s on the candidate vs {item['reference_s']:.4f}s "
             f"on the reference ({item['slowdown']}x, fastest of {item['runs']} run(s))." for item in perf["tests"]]
    notes.extend(f"Performance check: {problem}" for problem in perf["problems"])
    slow = [item for item in perf["tests"] if item["flagged"]]
    if slow:
        notes.append(f"Candidate is more than {perf['max_slowdown']:g}x slower than the reference on "
                     f"{len(slow)} timed test(s); check the algorithm ({perf['mode']}).")
    return (REVIEW if slow and perf["mode"] == "enforce" else None), notes


def stability_notes(stability, required):
    notes, escalate = [], None
    for phase, tests in stability["flaky"].items():
        for test, counts in tests.items():
            notes.append(f"Non-deterministic on {phase}: {test} failed {counts['failed']} of {counts['runs']} runs.")
            if test in required:
                escalate = REVIEW
    for phase, total in stability["reruns"].items():
        if phase not in stability["flaky"]:
            notes.append(f"{phase}: same outcome for every test across {total} runs.")
    for item in stability["order_dependent"]:
        notes.append(f"Order-dependent: {item['test']} is {item['suite']} in the full suite but {item['other']} "
                     f"when {item['how']}.")
        if item["test"] in required:
            escalate = REVIEW
    if stability["order_checked"] and not stability["order_dependent"]:
        notes.append("Order checks: same outcomes in reversed order and when required tests run alone.")
    for problem in stability["problems"]:
        notes.append(f"Extra run problem: {problem}")
        escalate = REVIEW
    return escalate, notes


def read_static(evidence, phase, tool, commit):
    path = evidence / f"{phase}.{tool}.json"
    if not path.is_file():
        return None
    data = read_json(path)
    require(data.get("commit") == commit, f"{phase}.{tool}: commit does not match")
    findings = data.get("findings")
    require(isinstance(findings, list) and all(isinstance(item, dict) and isinstance(item.get("path"), str)
                                               and type(item.get("line")) is int for item in findings),
            f"{phase}.{tool}: invalid findings")
    return {"available": data.get("available") is True, "exit_code": data.get("exit_code"),
            "error": data.get("error"), "findings": findings}


def check_static(evidence, commits, changed, mode):
    """New ruff and mypy errors in changed files under the repo's own configuration (guide section 4.7)."""
    notes, annotations, new_total, checked = [], [], 0, False
    for tool in STATIC_TOOLS:
        try:
            base, head = read_static(evidence, "base", tool, commits["base"]), read_static(evidence, "candidate", tool, commits["candidate"])
        except (ValueError, OSError) as exc:
            notes.append(f"{tool}: {exc}")
            continue
        if head is None:
            continue
        checked = True
        if not head["available"]:
            notes.append(f"{tool}: not installed in the test image; skipped.")
            continue
        if head["exit_code"] != 0 or (base and base["exit_code"] != 0 and base["available"]):
            notes.append(f"{tool}: did not finish cleanly ({head.get('error') or 'exit ' + str(head['exit_code'])}); "
                         "check the tool configuration.")
            continue
        seen = Counter((f["path"], f.get("code"), f.get("message")) for f in (base or {}).get("findings", []))
        fresh = []
        for finding in head["findings"]:
            key = (finding["path"], finding.get("code"), finding.get("message"))
            if finding["path"] not in changed:
                continue
            if seen[key]:
                seen[key] -= 1
            else:
                fresh.append(finding)
        new_total += len(fresh)
        notes.append(f"{tool}: {len(fresh)} new error(s) in changed files under the repository's configuration.")
        for finding in fresh[:20]:
            annotations.append(annotation("error" if mode == "enforce" else "warning", finding["path"],
                                          f"{tool} {finding.get('code')}: {finding.get('message')}", finding["line"] or None,
                                          f"K11 {tool}", "static-check"))
    status = FAIL if (new_total and mode == "enforce") else None
    return checked, status, notes, annotations, new_total


API_ERRORS = (
    re.compile(r"AttributeError: module '([\w.]+)' has no attribute '(\w+)'"),
    re.compile(r"AttributeError: type object '(\w+)' has no attribute '(\w+)'"),
    re.compile(r"AttributeError: '(\w+)' object has no attribute '(\w+)'"),
    re.compile(r"ImportError: cannot import name '(\w+)' from '([\w.]+)'"),
    re.compile(r"ModuleNotFoundError: No module named '([\w.]+)'"),
    re.compile(r"NameError: name '(\w+)' is not defined"),
    re.compile(r"TypeError: ([\w.]+)\(\) got an unexpected keyword argument '(\w+)'"),
    # JavaScript and TypeScript (Jest messages)
    re.compile(r"TypeError: ([\w.$]+) is not a function"),
    re.compile(r"ReferenceError: ([\w$]+) is not defined"),
    re.compile(r"Cannot find module '([^']+)'"),
)


def api_errors(message):
    """Exception lines that mean code called a module, name, attribute or keyword that does not exist."""
    return {match.group(0) for pattern in API_ERRORS for match in pattern.finditer(message or "")}


def runtime_api_errors(runs):
    """Candidate test failures caused by missing APIs that the same test did not hit on the base commit."""
    if not {"base", "candidate"} <= set(runs):
        return []
    base, head = runs["base"], runs["candidate"]
    found = {}
    for test, message in head.get("messages", {}).items():
        for error in sorted(api_errors(message) - api_errors(base.get("messages", {}).get(test))):
            found.setdefault(error, []).append(test)
    return [f"{error} (in {', '.join(tests[:3])}{' and more' if len(tests) > 3 else ''})"
            for error, tests in sorted(found.items())]


API_KINDS = {"missing-module": "imports a module that is not installed",
             "missing-name": "imports a name the module does not define",
             "missing-attribute": "uses an attribute the module does not define",
             "unexpected-keyword": "passes a keyword argument the function does not accept"}


def read_api(evidence, phase, commit):
    path = evidence / f"{phase}.api.json"
    if not path.is_file():
        return None
    data = read_json(path)
    require(data.get("commit") == commit, f"{phase}.api: commit does not match")
    findings = data.get("findings")
    require(isinstance(findings, list) and all(
        isinstance(item, dict) and isinstance(item.get("path"), str) and type(item.get("line")) is int
        and item.get("kind") in API_KINDS and isinstance(item.get("name"), str) for item in findings),
        f"{phase}.api: invalid findings")
    return {"available": data.get("available") is True, "exit_code": data.get("exit_code"), "findings": findings}


def check_api(evidence, commits, changed, mode):
    """Names the patch uses that do not exist in the test image: hallucinated imports, attributes and keywords."""
    try:
        base = read_api(evidence, "base", commits["base"])
        head = read_api(evidence, "candidate", commits["candidate"])
    except (ValueError, OSError) as exc:
        return None, [f"API check: {exc}"], [], []
    if head is None:
        return None, [], [], []
    if not head["available"] or head["exit_code"] != 0:
        return None, [f"API check: did not finish cleanly (exit {head['exit_code']}); is Python in the test image?"], [], []
    seen = {(item["path"], item["kind"], item["name"]) for item in (base or {}).get("findings", [])}
    fresh = [item for item in head["findings"]
             if item["path"] in changed and (item["path"], item["kind"], item["name"]) not in seen]
    if not fresh:
        return None, ["API check: every import, module attribute and keyword argument in changed files exists "
                      "in the test image."], [], []
    level = "error" if mode == "enforce" else "warning"
    notes = [f"API check: {item['path']} line {item['line']} {API_KINDS[item['kind']]}: {item['name']}."
             for item in fresh[:10]]
    if mode == "advisory":
        notes.append("API checks are advisory in this policy; findings do not change the verdict.")
    annotations = [annotation(level, item["path"], f"{API_KINDS[item['kind']].capitalize()}: {item['name']}.",
                              item["line"] or None, "K11 API check", "python-api") for item in fresh[:20]]
    hits = [f"{item['name']} ({item['path']} line {item['line']})" for item in fresh]
    return (FAIL if mode == "enforce" else None), notes, annotations, hits


def partial_fix(runs, target, holdout):
    """Describe a fix that makes some, but not all, FAIL_TO_PASS or held-out tests pass; None otherwise."""
    head = runs.get("candidate", {}).get("tests")
    if not head:
        return None
    passed = sorted(test for test in target if head.get(test) == "pass")
    failed = sorted(test for test in target if head.get(test) != "pass")
    if not passed or not failed:
        return None
    visible = [test for test in failed if test not in holdout]
    hidden = [test for test in failed if test in holdout]
    if hidden and not visible:
        text = (f"The patch fixes the visible examples but not the held-out cases: {', '.join(hidden[:5])} "
                f"still fail{'s' if len(hidden) == 1 else ''}")
    else:
        text = (f"Partial fix: {len(passed)} of {len(target)} target tests now pass, but "
                f"{', '.join(failed[:5])} still fail{'s' if len(failed) == 1 else ''}")
    return {"passed": passed, "failed": failed, "holdout_failed": hidden, "text": text}


def verify_manifest(evidence, required):
    """Check evidence files against the collector's manifest.json. Returns (provenance or None, issues)."""
    path = evidence / "manifest.json"
    if not path.is_file():
        return None, (["Evidence manifest.json is missing, and this policy requires one."] if required else [])
    try:
        manifest = read_json(path)
        require(type(manifest.get("version")) is int and manifest["version"] == 1, "unsupported manifest version")
        files = manifest.get("files")
        require(isinstance(files, dict) and files and all(
            isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for k, v in files.items()),
            "manifest files must map paths to sha256 digests")
    except (ValueError, OSError) as exc:
        return None, [f"Evidence manifest is invalid: {exc}"]
    issues = []
    root = evidence.resolve()
    for name, digest in sorted(files.items()):
        target = (evidence / name)
        if ".." in Path(name).parts or Path(name).is_absolute() or not target.resolve().is_relative_to(root):
            issues.append(f"Evidence manifest lists a path outside the evidence directory: {name}")
        elif not target.is_file() or target.is_symlink():
            issues.append(f"Evidence file in the manifest is missing: {name}")
        elif sha256_file(target) != digest:
            issues.append(f"Evidence file changed after collection: {name}")
    listed = set(files)
    for item in sorted(evidence.rglob("*")):
        relative = item.relative_to(evidence).as_posix()
        if item.suffix in (".json", ".xml") and relative != "manifest.json" and relative not in listed:
            issues.append(f"Evidence file was added after collection: {relative}")
    provenance = {"manifest_sha256": sha256_file(path), "files": len(files), "verified": not issues,
                  "generator": manifest.get("generator"), "collector_sha256": manifest.get("collector_sha256"),
                  "github": manifest.get("github") if isinstance(manifest.get("github"), dict) else None}
    return provenance, issues[:10]


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def check_contract(repo, trees, runs, issues, options):
    if options is None:
        return None
    items, parsed = [], {}
    phases = tuple(trees)
    for call in options["python_calls"]:
        path, symbol = call["path"], call["symbol"]
        args = ", ".join([*["arg"] * call["positional"], *(f"{name}=..." for name in call["keywords"])])
        label = f"{path}:{symbol}({args})"
        mode, status, note = None, PASS, ("Declared call binds in base and candidate." if phases == PR_PHASES else
                                          "Declared call binds in base, reference and candidate.")
        for phase in phases:
            blob = trees[phase].get(path)
            try:
                if blob not in parsed:
                    parsed[blob] = ast.parse(blob_source(repo, blob)) if blob else ast.Module(body=[])
                signature, unknown = compatibility.declared_signature(parsed[blob], symbol)
            except (ValueError, SyntaxError, RecursionError, subprocess.SubprocessError, OSError):
                signature, unknown = None, "source is not a readable Python definition"
            if unknown:
                status, note = REVIEW, f"{phase}: {unknown}."
            elif signature is None:
                status, note = (FAIL if phase == "candidate" else REVIEW), f"{phase}: direct definition is missing."
            else:
                shape, is_async = signature
                problem = compatibility.binds(shape, call) or (
                    "sync/async calling convention changed" if mode is not None and mode != is_async else None)
                mode = is_async
                if problem:
                    status, note = (FAIL if phase == "candidate" else REVIEW), f"{phase}: {problem}."
            if status != PASS:
                break
        items.append({"kind": "python_call", "id": label, "status": status, "note": note})
    for test in options["tests"]:
        outcomes = {phase: runs.get(phase, {}).get("tests", {}).get(test, "unverified") for phase in phases}
        if issues or any(outcomes[phase] != "pass" for phase in phases[:-1]):
            status = REVIEW
        else:
            status = {"pass": PASS, "failure": FAIL}.get(outcomes["candidate"], REVIEW)
        note = ", ".join(f"{phase}: {value}" for phase, value in outcomes.items())
        if issues:
            note += "; run evidence cannot be trusted"
        items.append({"kind": "test", "id": test, "status": status, "note": note, **outcomes})
    statuses = {item["status"] for item in items}
    return {"status": FAIL if FAIL in statuses else REVIEW if REVIEW in statuses else PASS, "items": items}


def sensitivity_commit(repo, base, reference, control):
    commit = sha_commit(repo, control["commit"])
    require(commit not in (base, reference), f"{control['id']}: a control must be distinct from base and reference")
    try:
        git(repo, "merge-base", "--is-ancestor", base, commit)
    except subprocess.CalledProcessError as exc:
        raise EvidenceError(f"{control['id']}: base must be an ancestor of the control") from exc
    return commit


def check_sensitivity(repo, evidence, commits, runs, target, regressions, controls, manifest_issues):
    if not controls:
        return None
    reference = runs.get("reference", {})
    base = runs.get("base", {})
    before, expected = base.get("tests", {}), reference.get("tests", {})
    qualified = (not manifest_issues and reference.get("exit_code") == 0 and base.get("image") == reference.get("image")
                 and set(before) == set(expected) and {test for test, outcome in before.items() if outcome == "failure"} == target
                 and all(before.get(test) == "pass" for test in regressions)
                 and all(expected.get(test) == "pass" for test in target | regressions))
    items = []
    for control in controls:
        ident, required = control["id"], control["expected_failures"]
        observed, status = [], "UNVERIFIED"
        try:
            require(qualified, "first qualify base and reference evidence")
            require(all(expected.get(test) == "pass" for test in required), "expected failures must pass on reference")
            commit = sensitivity_commit(repo, commits["base"], commits["reference"], control)
            run = read_run(evidence, f"reference.control-{ident}", commit)
            require(run["image"] == reference["image"], "control used a different Docker image")
            require(set(run["tests"]) == set(expected), "control test inventory differs from reference")
            require(all(run["tests"][test] != "skipped" for test in required), "a named assertion was skipped in the control")
            observed = sorted(test for test, outcome in run["tests"].items() if outcome == "failure")
            if set(required) <= set(observed):
                status, note = "CAUGHT", "All named assertions caught the wrong patch."
            elif not observed:
                status, note = "SURVIVED", "The wrong patch passed the suite. Add assertions for the named behavior."
            else:
                status, note = "MISSED", "The suite failed, but not on every named assertion for this behavior."
        except (ValueError, OSError, ET.ParseError, subprocess.SubprocessError) as exc:
            note = str(exc)
        items.append({**control, "status": status, "observed_failures": observed, "note": note})
    states = {item["status"] for item in items}
    health = "WARN" if states & {"SURVIVED", "MISSED"} else "UNVERIFIED" if "UNVERIFIED" in states else PASS
    return {"status": health, "controls": items}


def check_matrix(runs, target, regressions):
    base, ref, head = (runs[key]["tests"] for key in PHASES)
    required = target | regressions
    notes = [f"{phase}: exit {runs[phase]['exit_code']}, {len(runs[phase]['tests'])} test(s)"
             for phase in PHASES]
    if not required <= set(base) or not required <= set(ref):
        return area(REVIEW, *notes, "Required tests missing from baseline or reference."), area(REVIEW, "Unqualified benchmark.")
    if ({k for k, v in base.items() if v == "failure"} != target or
            any(base[k] != "pass" for k in regressions) or
            any(ref[k] != "pass" for k in required) or runs["reference"]["exit_code"] != 0 or set(base) != set(ref)):
        return area(REVIEW, *notes, "Base must fail exactly the target cases; reference must pass required tests with the same suite."), area(REVIEW, "Check the benchmark, test or requirement before judging the patch.")
    if set(base) != set(head):
        return area(FAIL, *notes, "Candidate test inventory differs from the qualified baseline."), area(FAIL, "Investigate missing or extra test IDs and possible harness changes.")
    changed = [f"{key}: {head[key]}" for key in sorted(required) if head[key] != "pass"]
    lost = [key for key in sorted(base) if base[key] == "pass" and head[key] != "pass"]
    if changed or lost or runs["candidate"]["exit_code"] != 0:
        return area(FAIL, *notes, *changed, *(f"Baseline pass lost: {key}" for key in lost)), area(
            FAIL, "The qualified task did not resolve cleanly. Inspect the failing tests before classifying the cause.")
    return area(PASS, *notes, "Same JUnit test inventory on base, reference and candidate."), area(
        PASS, f"{len(target)} FAIL_TO_PASS and {len(regressions)} PASS_TO_PASS cases passed; no baseline pass was lost.")


def check_pr_matrix(runs, target, regressions):
    base, candidate = (runs[phase]["tests"] for phase in PR_PHASES)
    notes = [f"{phase}: exit {runs[phase]['exit_code']}, {len(runs[phase]['tests'])} test(s)" for phase in PR_PHASES]
    missing, extra = set(base) - set(candidate), set(candidate) - set(base)
    failed = missing | {
        test for test, outcome in candidate.items()
        if (outcome == "failure" and base.get(test) != "failure")
        or (outcome == "skipped" and base.get(test) in ("pass", "failure"))
        or (test in target and base.get(test) == "failure" and outcome != "pass")
    }
    inherited = sorted(test for test in (set(base) & set(candidate)) - target if base[test] == candidate[test] == "failure")
    review = []
    if inherited:
        review.append(f"Unchanged base failure(s): {', '.join(inherited[:5])}.")
    bad_base = sorted({test for test in target if base.get(test) != "failure"} |
                      {test for test in regressions if base.get(test) != "pass"})
    if bad_base:
        review.append(f"Required outcomes were not established on base: {', '.join(bad_base[:5])}.")
    if not {"pass", "failure"}.intersection(base.values()):
        review.append("All base cases were skipped; there is no behavioral baseline.")
    if "pass" not in candidate.values():
        review.append("No candidate test demonstrated a passing outcome.")
    if missing or extra:
        notes.append(f"Candidate test inventory differs from base: {len(missing)} missing, {len(extra)} extra.")
    notes.extend(f"{test}: {base.get(test, 'missing')} -> {candidate.get(test, 'missing')}" for test in sorted(failed)[:20])
    if failed or extra:
        return area(FAIL, *notes, *review), area(FAIL, "Trusted suite regressed or the test inventory changed."), sorted(failed), review
    if review:
        return area(REVIEW, *notes, *review), area(REVIEW, "The PR cannot pass until the baseline evidence is resolved."), [], review
    return area(PASS, *notes, "Same inventory and no lost baseline passes."), area(
        PASS, "The candidate passed the trusted comparison; no reference fix was required."), [], review


def check_gaming(repo, commits, changed, allowed, findings, options):
    """Apply anti-gaming signals to the benchmark area. Returns (status change, notes, annotations)."""
    if options["anti_gaming"] == "off":
        return None, [], []
    notes, annotations = [], []
    errors = warnings = 0
    for item in findings:
        level = "error" if item["severity"] == "error" else "warning"
        errors += level == "error"
        warnings += level == "warning"
        notes.append(f"Anti-gaming: {item['path']} line {item['line']}: {item['label']}.")
        annotations.append(annotation(level, item["path"], f"Possible test gaming: {item['label']}.", item["line"],
                                      "K11 anti-gaming check", "anti-gaming"))
    ratio = options["max_churn_ratio"]
    if ratio is not None:
        scoped = [path for path in changed if matches(path, allowed)]
        candidate = churn(repo, commits["base"], commits["candidate"], scoped)
        reference = churn(repo, commits["base"], commits["reference"], scoped)
        if reference and candidate > ratio * reference:
            warnings += 1
            notes.append(f"Anti-gaming: candidate changed {candidate} lines, over {ratio}x the reference fix's {reference}.")
    if not notes:
        return None, ["Anti-gaming: no test-detection, special-casing, hard-coded test literal or churn signals."], []
    if options["anti_gaming"] == "advisory":
        return None, [*notes, "Anti-gaming is advisory in this policy; signals do not change the verdict."], annotations
    return (FAIL if errors else REVIEW if warnings else None), notes, annotations


def apply_checks(repo, evidence, options, commits, changed, runs, results, annotations, inputs=None):
    """Run plugin checks (k11_eval.plugins). They may only make an area stricter. Returns (details, secondary)."""
    context = {"repo": repo, "evidence": evidence, "policy": options["raw"], "commits": commits, "changed": changed,
               "runs": runs, "areas": results, "inputs": dict(inputs or {})}
    found, problems = plugins.run_checks(context, options["checks"])
    details, secondary = {}, []
    for name, result in found:
        target = results[result.area]
        target["notes"].extend(result.notes)
        annotations.extend(result.annotations)
        secondary.extend(result.secondary)
        if result.status == FAIL or (result.status == REVIEW and target["status"] == PASS):
            target["status"] = result.status
        details[name] = {"area": result.area, "status": result.status, "details": result.details or {}}
    if problems:  # a check that was asked for but gave no usable answer: a person has to look
        results["benchmark"]["notes"].extend(problems)
        if results["benchmark"]["status"] == PASS:
            results["benchmark"]["status"] = REVIEW
    return details, secondary


def test_comparisons(runs, target, regressions, holdout=frozenset(), mode="benchmark"):
    groups = (("FAIL_TO_PASS", target - holdout), ("HOLDOUT", target & holdout), ("PASS_TO_PASS", regressions))
    phases = PHASES
    if mode == "pr":
        phases = PR_PHASES
        base, candidate = (runs.get(phase, {}).get("tests", {}) for phase in phases)
        observed = {test for test in set(base) | set(candidate)
                    if base.get(test) != candidate.get(test) or candidate.get(test) == "failure"}
        groups += (("PR_OBSERVED", observed - target - regressions),)
    return [{"id": test, "group": group,
             **{phase: runs.get(phase, {}).get("tests", {}).get(
                 test, "missing" if mode == "pr" and phase in runs else "unverified") for phase in phases}}
            for group, tests in groups for test in sorted(tests)]


def evaluate(repo, policy, evidence, base, reference, head, provenance=None, attested=False, trace=None, mode="benchmark"):
    """Score one candidate. provenance is (details, issues) from verify_manifest when the caller checked it already.

    trace is an optional agent log (k11 trace v1 or a Claude Code transcript) for the advisory trace audit.
    """
    pr = mode == "pr"
    target, regressions, allowed, protected, options = read_policy(policy, mode)
    require(not reference if pr else bool(reference), "PR mode does not accept a reference" if pr else "Benchmark mode requires a reference")
    phases, inputs = (PR_PHASES, (base, head)) if pr else (PHASES, (base, reference, head))
    commits = {phase: sha_commit(repo, value) for phase, value in zip(phases, inputs)}
    require(len(set(commits.values())) == len(phases), "Base and candidate must be distinct commits" if pr else
            "Base, reference and candidate must be distinct commits")
    for commit in inputs[1:]:
        git(repo, "merge-base", "--is-ancestor", base, commit)
    before, after = tree(repo, base), tree(repo, head)
    reference_tree = None if pr else tree(repo, reference)
    changed = sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))
    restricted = [path for path in changed if matches(path, protected) or not matches(path, allowed)]
    scope = area(FAIL, *(f"Protected or out-of-scope change: {path}" for path in restricted)) if restricted else area(
        PASS if changed else REVIEW, f"{len(changed)} changed paths; evaluated against the supplied scope.")
    scope_label = "PR" if pr else "benchmark"
    annotations = [annotation("error", path, f"Protected or out-of-scope change for this {scope_label} policy.", rule="git-scope")
                   for path in restricted]
    runs, issues = {}, []
    details, manifest_issues = provenance if provenance is not None else verify_manifest(evidence, options["require_manifest"])
    issues.extend(manifest_issues)
    if details is not None:
        details = {**details, "attested": bool(attested)}
    candidate_patch = None
    if (evidence / "candidate.apply.json").is_file():
        try:
            candidate_patch = read_json(evidence / "candidate.apply.json")
            require(candidate_patch.get("applied") is True and candidate_patch.get("commit") == head,
                    "candidate.apply.json does not match the candidate commit")
        except (ValueError, OSError) as exc:
            issues.append(f"candidate: {exc}")
    for phase, commit in commits.items():
        try:
            runs[phase] = read_run(evidence, phase, commit)
        except (ValueError, OSError, ET.ParseError) as exc:
            problem = str(exc)
            issues.append(problem if problem.startswith(f"{phase}:") else f"{phase}: {problem}")
    if not issues and len({run["image"] for run in runs.values()}) != 1:
        issues.append("Base and candidate must use the same Docker image ID." if pr else
                      "All three runs must use the same Docker image ID.")
    pr_failed, pr_review = [], []
    if issues:
        docker, testing, benchmark = area(REVIEW, *issues), area(REVIEW, "Fix or supply run evidence first."), area(
            REVIEW, "No verified PR comparison is possible yet." if pr else "No verified benchmark verdict is possible yet.")
    else:
        docker = area(PASS, f"Same recorded image across all runs: {runs['base']['image']}", "All runs recorded network=none and no OOM kill.")
        if pr:
            testing, benchmark, pr_failed, pr_review = check_pr_matrix(runs, target, regressions)
        else:
            testing, benchmark = check_matrix(runs, target, regressions)
    stability = None
    if not issues:
        required = target | regressions
        if pr:
            required |= set(runs["base"]["tests"]) | set(runs["candidate"]["tests"])
        stability = check_stability(evidence, commits, runs, required)
        escalate, notes = stability_notes(stability, required)
        testing["notes"].extend(notes)
        if escalate == REVIEW and testing["status"] == PASS:
            testing["status"] = REVIEW
        elif escalate == REVIEW and testing["status"] == FAIL:
            flaky = stability["flaky"].get("candidate", {})
            if pr:
                if pr_failed and set(pr_failed) <= set(flaky) and set(runs["base"]["tests"]) == set(runs["candidate"]["tests"]):
                    testing["status"] = benchmark["status"] = REVIEW
                    testing["notes"].append("The detected regressions are non-deterministic on the candidate.")
            elif any(test in flaky for test in required):
                testing["status"] = REVIEW
                testing["notes"].append("A required test is non-deterministic on the candidate, so the failure is not conclusive.")
    info = repo_map(repo, after)
    python, python_annotations, gaming = check_python(repo, before, after, changed, reference_tree, info)
    if pr and python["status"] == REVIEW:
        python = area(PASS, *repo_map_notes(info), "No retained Python sources changed; Python compilation is not applicable.")
    static_checked, static_status, static_notes, static_annotations, static_new = (False, None, [], [], 0)
    if options["static_checks"] != "off":
        static_checked, static_status, static_notes, static_annotations, static_new = check_static(
            evidence, commits, set(changed), options["static_checks"])
        python["notes"].extend(static_notes)
        python_annotations.extend(static_annotations)
        if static_status == FAIL:
            python["status"] = FAIL
    api_hits = []
    if options["api_checks"] != "off":
        api_status, api_notes, api_annotations, api_hits = check_api(evidence, commits, set(changed), options["api_checks"])
        python["notes"].extend(api_notes)
        python_annotations.extend(api_annotations)
        if api_status == FAIL:
            python["status"] = FAIL
    annotations = python_annotations + annotations
    escalation, gaming_notes, gaming_annotations = check_gaming(repo, commits, changed, allowed, gaming, options)
    benchmark["notes"].extend(gaming_notes)
    annotations.extend(gaming_annotations)
    if escalation == FAIL or (escalation == REVIEW and benchmark["status"] == PASS):
        benchmark["status"] = escalation
    performance, slow = None, []
    if options["performance"] and not issues:
        performance = check_performance(evidence, commits, runs, options["performance"])
        perf_escalation, perf_notes = performance_notes(performance)
        benchmark["notes"].extend(perf_notes)
        slow = [f"{item['test']} is {item['slowdown']}x slower than the reference" for item in performance["tests"]
                if item["flagged"]]
        if perf_escalation == REVIEW and benchmark["status"] == PASS:
            benchmark["status"] = REVIEW
    mutation, mutation_escalation = None, None
    if not pr and not issues:
        mutation = check_mutation(repo, evidence, commits, runs, options["mutation"])
        mutation_escalation, notes = mutation_notes(mutation)
        benchmark["notes"].extend(notes)
        if mutation_escalation == REVIEW and benchmark["status"] == PASS:
            benchmark["status"] = REVIEW
    trees = {"base": before, "candidate": after} if pr else dict(zip(PHASES, (before, reference_tree, after)))
    contract = check_contract(repo, trees, runs, issues,
                              options["contract_compatibility"])
    sensitivity = check_sensitivity(repo, evidence, commits, runs, target, regressions, options["test_sensitivity"],
                                    manifest_issues)
    if contract:
        benchmark["notes"].append(f"Contract compatibility: {contract['status']} for {len(contract['items'])} declaration(s).")
        if contract["status"] == FAIL or (contract["status"] == REVIEW and benchmark["status"] == PASS):
            benchmark["status"] = contract["status"]
    results = dict(zip((key for key, _, _ in AREAS), (python, testing, docker, benchmark, scope)))
    check_details, plugin_secondary = apply_checks(repo, evidence, options, commits, changed, runs, results, annotations,
                                                   {"trace": Path(trace)} if trace else None)
    statuses = {value["status"] for value in results.values()}
    comparisons = test_comparisons(runs, target, regressions, options["holdout"], mode)
    failed_tests = pr_failed if pr else [item["id"] for item in comparisons if item["candidate"] not in ("pass", "unverified")]
    if not pr and "candidate" in runs and "base" in runs:
        candidate_tests = runs["candidate"]["tests"]
        failed_tests.extend(test for test, outcome in sorted(runs["base"]["tests"].items())
                            if outcome == "pass" and candidate_tests.get(test) != "pass" and test not in failed_tests)
    verdict = FAIL if FAIL in statuses else REVIEW if REVIEW in statuses else PASS
    validation = [] if pr else task_validation(runs, issues, target, regressions, stability, mutation)
    if sensitivity:
        validation.append({"check": "Named known-bad controls are rejected by the specified assertions (advisory)",
                           "status": {PASS: "pass", "WARN": "warn", "UNVERIFIED": "unverified"}[sensitivity["status"]]})
    contract_items = contract["items"] if contract else []
    sensitivity_note = (f"test sensitivity is {sensitivity['status']}: see named controls before relying on this benchmark"
                        if sensitivity and sensitivity["status"] != PASS else "")
    quality = sum(item.get("rule") == "python-quality" for item in annotations)
    extras = {"static_new": static_new, "static_fail": static_status == FAIL, "slow": slow,
              "perf_hints": sum(item.get("rule") == "python-performance" for item in annotations),
              "unstable": [note for note in testing["notes"] if note.startswith(("Non-deterministic", "Order-dependent", "Extra run"))],
              "api_static": api_hits, "api_runtime": runtime_api_errors(runs) if not issues else [],
              "partial": partial_fix(runs, target, options["holdout"]) if testing["status"] == FAIL else None,
              "plugin_secondary": plugin_secondary, "pr": pr, "pr_review": pr_review,
              "contract_break": [f"{item['id']}: {item['note']}" for item in contract_items if item["status"] == FAIL],
              "contract_review": [f"{item['id']}: {item['note']}" for item in contract_items if item["status"] == REVIEW],
              "sensitivity_note": sensitivity_note,
              "surviving_mutants": mutation["survived"] if mutation and mutation["score"] is not None else 0,
              "weak_tests": (f"{mutation['survived']} of {mutation['killed'] + mutation['survived']} mutants of the "
                             "reference fix") if mutation_escalation == REVIEW else "",
              "plugin_review": [f"the {name} check needs review" for name, item in check_details.items()
                                if item["status"]]}
    if extras["api_runtime"]:
        testing["notes"].extend(f"Missing API at run time: {error}." for error in extras["api_runtime"][:5])
    summary = written_verdict(verdict, results, issues, failed_tests, gaming_notes, quality, info, validation, extras)
    return {"schema_version": 1, "verdict": verdict, "verdict_summary": summary, "task_validation": validation,
            **({"mode": "pr"} if pr else {}),
            "repo_map": info,
            "weight_passing": sum(weight for key, _, weight in AREAS if results[key]["status"] == PASS),
            "commits": commits, "changed_paths": changed, "test_comparisons": comparisons,
            "failed_tests": failed_tests, "annotations": annotations[:MAX_ANNOTATIONS], "performance": performance,
            "provenance": details, "candidate_patch": candidate_patch, "checks": check_details, "mutation": mutation,
            **({"contract_compatibility": contract} if contract else {}),
            **({"test_sensitivity": sensitivity} if sensitivity else {}),
            "areas": [{"id": key, "name": "PR behavior and patch correctness" if pr and key == "benchmark" else name,
                       "weight": weight, **results[key]} for key, name, weight in AREAS],
            "manual_review": "Check task ambiguity, test fairness, hard-coding and whether the patch fixes the root cause. Status is not independent attestation of the supplied artifacts."}


def read_apply(evidence):
    """The collector's record of applying a candidate patch, or None when the candidate was a commit."""
    path = evidence / "candidate.apply.json"
    if not path.is_file():
        return None
    record = read_json(path)
    require(type(record.get("applied")) is bool, "candidate.apply.json: applied must be true or false")
    require(not record["applied"] or (isinstance(record.get("commit"), str)
                                      and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", record["commit"])),
            "candidate.apply.json: an applied patch needs its full commit SHA")
    return record


def not_applied_report(repo, policy, evidence, base, reference, record, provenance=None):
    """FAIL scorecard for a candidate patch that did not apply to the base commit, so no candidate exists to test."""
    target, regressions, _, _, options = read_policy(policy)
    commits = {"base": sha_commit(repo, base), "reference": sha_commit(repo, reference), "candidate": None}
    require(record.get("base") in (None, base), "candidate.apply.json was recorded against a different base commit")
    details, issues = provenance if provenance is not None else verify_manifest(evidence, options["require_manifest"])
    issues = list(issues)
    runs = {}
    for phase in ("base", "reference"):
        try:
            runs[phase] = read_run(evidence, phase, commits[phase])
        except (ValueError, OSError, ET.ParseError) as exc:
            issues.append(f"{phase}: {exc}")
    error = str(record.get("error") or "git apply rejected the patch")[:500]
    skipped = "Not evaluated: the candidate patch did not apply, so there is no candidate commit to test."
    results = {"python": area(REVIEW, skipped), "testing": area(REVIEW, skipped),
               "docker": area(REVIEW, *issues) if issues else area(PASS, "Base and reference evidence is consistent."),
               "benchmark": area(FAIL, "No candidate was produced, so the task is not resolved."),
               "git": area(FAIL, f"The candidate patch did not apply to the base commit: {error}")}
    validation = task_validation(runs, issues, target, regressions)
    secondary = [f"patch sha256 {record['patch_sha256']}"] if isinstance(record.get("patch_sha256"), str) else []
    summary = {"outcome": "FAIL", "category": "patch_did_not_apply", "category_label": "Patch did not apply",
               "defect_type": "patch_did_not_apply",
               "reason": f"The candidate patch did not apply to the base commit: {error}", "secondary": secondary,
               "not_a_defect": "", "recommendation": "Reject: regenerate the patch against the exact base commit.",
               "confidence": "High: git apply is deterministic for a given patch and base tree."}
    summary["text"] = (f"Outcome: FAIL (Patch did not apply). {summary['reason'].rstrip('.')}. "
                       + (f"Secondary: {'; '.join(secondary)}. " if secondary else "")
                       + f"Recommendation: {summary['recommendation']}")
    return {"schema_version": 1, "verdict": FAIL, "verdict_summary": summary, "task_validation": validation,
            "repo_map": None, "weight_passing": sum(weight for key, _, weight in AREAS if results[key]["status"] == PASS),
            "commits": commits, "changed_paths": [], "test_comparisons": test_comparisons(runs, target, regressions, options["holdout"]),
            "failed_tests": [], "annotations": [], "performance": None, "provenance": details,
            "candidate_patch": record,
            "areas": [{"id": key, "name": name, "weight": weight, **results[key]} for key, name, weight in AREAS],
            "manual_review": "Check that the patch was generated against the base commit given to the model."}


TRI = {True: "yes", False: "no", None: "n/a"}


def trace_details(report):
    """The agent-trace audit result stored in the scorecard, or None."""
    entry = (report.get("checks") or {}).get("trace-audit") or {}
    details = entry.get("details") or {}
    return details if "stats" in details else None


def optional_rubric_tables(report):
    contract = report.get("contract_compatibility")
    if contract:
        yield "Contract compatibility", f"{contract['status']} (opt-in gate)", ("Declaration", "Status", "Evidence"), [
            (item["id"], item["status"], item["note"]) for item in contract["items"]]
    sensitivity = report.get("test_sensitivity")
    if sensitivity:
        def show(tests):
            suffix = f" (+{len(tests) - 8} more)" if len(tests) > 8 else ""
            return (", ".join(tests[:8]) or "None") + suffix

        yield "Test sensitivity", f"{sensitivity['status']} (advisory benchmark health check)", (
            "Control", "Status", "Expected failures", "Observed failures", "Evidence"), [
            (item["id"], item["status"], show(item["expected_failures"]), show(item["observed_failures"]), item["note"])
            for item in sensitivity["controls"]]


def markdown(report):
    def safe(s):
        return re.sub(r"[&<>\\`*\[\]|~]", lambda m: f"&#{ord(m[0])};", s.replace("\n", " ").replace("\r", " "))

    lines = [f"# K11 AI Python Code Eval: {report['verdict']}", "", f"Passing area weights: {report['weight_passing']}/100. All five areas must pass.", ""]
    pr = report.get("mode") == "pr"
    phases = PR_PHASES if pr else PHASES
    if pr:
        lines.append("- Mode: PR (trusted base vs candidate; no reference fix)")
    lines.extend(f"- {phase.title()}: `{sha}`" if sha else f"- {phase.title()}: none (patch did not apply)"
                 for phase, sha in report["commits"].items())
    prov = report.get("provenance")
    if prov:
        lines.append(f"- Evidence: {'verified against' if prov['verified'] else 'does not match'} the collector manifest "
                     f"({prov['files']} files, sha256 `{prov['manifest_sha256'][:12]}`)"
                     + ("; signed attestation verified" if prov.get("attested") else ""))
    summary = report.get("verdict_summary")
    if summary:
        lines.extend(["", "## Verdict", "", f"**{summary['category_label']}.** {safe(summary['text'])}", "",
                      f"_Confidence:_ {safe(summary['confidence'])}"])
    if report.get("task_validation"):
        marks = {"pass": "PASS", "fail": "FAIL", "warn": "WARN", "unverified": "UNVERIFIED", "manual": "MANUAL"}
        lines.extend(["", "## Task validation", ""])
        lines.extend(f"- {marks[item['status']]}: {safe(item['check'])}" for item in report["task_validation"])
    for result in report["areas"]:
        lines.extend(["", f"## {result['name']} ({result['weight']}%): {result['status']}", ""])
        lines.extend(f"- {safe(note)}" for note in result["notes"])
    lines.extend(["", "## PR Test Evidence" if pr else "## Required Test Evidence", "",
                  "| Test | Group | " + " | ".join(phase.title() for phase in phases) + " |",
                  "| " + " | ".join("---" for _ in range(2 + len(phases))) + " |"])
    for item in report["test_comparisons"]:
        lines.append("| " + " | ".join(safe(item[key]) for key in ("id", "group", *phases)) + " |")
    if pr and not report["test_comparisons"]:
        lines.extend(["", "No changed or explicitly required test outcomes to list."])
    for title, description, columns, rows in optional_rubric_tables(report):
        lines.extend(["", f"## {title}", "", description, "", "| " + " | ".join(columns) + " |",
                      "| " + " | ".join("---" for _ in columns) + " |"])
        lines.extend("| " + " | ".join(safe(cell) for cell in row) + " |" for row in rows)
    perf = report.get("performance")
    if perf and perf.get("tests"):
        lines.extend(["", f"## Performance (flag above {perf['max_slowdown']:g}x the reference, {perf['mode']})", "",
                      "| Test | Reference (s) | Candidate (s) | Slowdown | Flagged |", "| --- | ---: | ---: | ---: | --- |"])
        lines.extend(f"| {safe(item['test'])} | {item['reference_s']:.4f} | {item['candidate_s']:.4f} | {item['slowdown']}x | "
                     f"{'yes' if item['flagged'] else 'no'} |" for item in perf["tests"])
    mutation = report.get("mutation")
    if mutation and mutation.get("mutants"):
        score_text = "n/a" if mutation["score"] is None else f"{mutation['score']:.0%}"
        lines.extend(["", f"## Mutation testing of the task's tests ({mutation['mode']})", "",
                      f"Killed {mutation['killed']}, survived {mutation['survived']}, errors {mutation['errors']}; "
                      f"score {score_text} (threshold {mutation['min_score']:.0%}).", ""])
        lines.extend(f"- Survived: `{safe(item['path'])}` {safe(item['description'])} ({safe(item['operator'])})"
                     for item in mutation["surviving"])
    trace = trace_details(report)
    if trace:
        stats = trace["stats"]
        lines.extend(["", "## Agent trace audit (" + ("advisory: does not affect the verdict" if trace["mode"] == "advisory"
                                                    else "enforced: high findings need review") + ")", "",
                      f"Format `{safe(trace['format'])}`" + (f", agent `{safe(trace['agent'])}`" if trace.get("agent") else "")
                      + (f", model `{safe(trace['model'])}`" if trace.get("model") else "") + ".", "",
                      "| Commands | Reads | Edits | Test runs | Passing | Tested after last edit | Claimed success |",
                      "| --- | --- | --- | --- | --- | --- | --- |",
                      f"| {stats['commands']} | {stats['reads']} | {stats['edits']} | {stats['test_runs']} | "
                      f"{stats['passing_test_runs']} | {TRI[stats['tested_after_last_edit']]} | "
                      f"{'yes' if stats['claimed_success'] else 'no'} |", ""])
        lines.extend(f"- **{item['severity']}** `{item['rule']}` (step {item.get('step', '?')}): {safe(item['message'])}"
                     for item in trace["findings"][:20])
        if not trace["findings"]:
            lines.append("- No process findings.")
    judge = report.get("advisory_judge")
    if judge:
        lines.extend(["", "## Advisory LLM review (does not affect the verdict)", ""])
        if judge.get("skipped"):
            lines.append(f"- Skipped: {safe(judge['skipped'])}")
        else:
            lines.append(f"- Model: `{safe(judge['model'])}`. {safe(judge['summary'])}")
            lines.extend(f"- {safe(JUDGE_LABELS.get(key, key))}: {item['score']}/5. {safe(item['rationale'])}"
                         for key, item in judge["scores"].items())
            lines.extend(f"- Concern: {safe(text)}" for text in judge.get("concerns", []))
            lines.extend(f"- Faster alternative: {safe(item['issue'])} Try: {safe(item['suggestion'])}"
                         for item in judge.get("faster_alternatives", []))
    return "\n".join([*lines, "", f"**Human review:** {report['manual_review']}", ""])


JUDGE_LABELS = {"root_cause": "Fixes the root cause, not the symptom", "readability": "Readability",
                "scope": "Focused scope", "efficiency": "Suitable algorithm and data structures"}


HTML_CSS = """
:root{--pass:#1a7f37;--fail:#cf222e;--review:#9a6700;--muted:#59636e;--line:#d1d9e0;--bg:#f6f8fa}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;color:#1f2328;background:#fff}
main{max-width:1040px;margin:0 auto;padding:32px 24px 48px}h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:32px 0 12px}
.sub{color:var(--muted);margin:0 0 20px}.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-weight:600;font-size:13px;color:#fff;vertical-align:middle}
.PASS{background:var(--pass)}.FAIL,.ERROR{background:var(--fail)}.NEEDS_REVIEW{background:var(--review)}
.hero{display:flex;gap:24px;align-items:center;flex-wrap:wrap;padding:20px;border:1px solid var(--line);border-radius:10px;background:var(--bg)}
.hero .big{font-size:30px;font-weight:700}.meter{flex:1;min-width:220px}.bar{height:10px;border-radius:6px;background:#e6eaef;overflow:hidden}
.bar span{display:block;height:100%;background:var(--pass)}code{font:13px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--bg);padding:1px 5px;border-radius:4px;word-break:break-all}
.areas{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.area{border:1px solid var(--line);border-radius:10px;padding:14px 16px;border-top:4px solid var(--line)}
.area.s-PASS{border-top-color:var(--pass)}.area.s-FAIL{border-top-color:var(--fail)}.area.s-NEEDS_REVIEW{border-top-color:var(--review)}
.area h3{font-size:15px;margin:0 0 6px;display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.area h3 .badge{flex:none;white-space:nowrap}.area ul{margin:0;padding-left:18px;color:#31373d;font-size:14px;overflow-wrap:anywhere}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{background:var(--bg);font-weight:600}td.num,th.num{text-align:right}.o-pass{color:var(--pass);font-weight:600}
.o-failure,.o-error,.o-skipped,.o-error-run{color:var(--fail);font-weight:600}.o-unverified{color:var(--muted)}
.lvl-error{color:var(--fail);font-weight:600}.lvl-warning{color:var(--review);font-weight:600}
.note{margin-top:28px;padding:14px 16px;border-left:4px solid var(--review);background:#fff8c5;border-radius:6px}
.verdict{margin-top:20px;padding:4px 20px 16px;border:1px solid var(--line);border-left:6px solid var(--muted);border-radius:10px}
.verdict.s-PASS{border-left-color:var(--pass)}.verdict.s-FAIL{border-left-color:var(--fail)}
.verdict.s-NEEDS_REVIEW{border-left-color:var(--review)}.verdict h2{margin-top:14px}.v-pass{color:var(--pass);font-weight:600}.v-fail{color:var(--fail);font-weight:600}
.v-manual,.v-unverified{color:var(--muted);font-weight:600}.v-warn{color:var(--review);font-weight:600}
footer{margin-top:32px;color:var(--muted);font-size:13px}.pk{display:flex;align-items:center;gap:8px}.pk .bar{width:90px}
"""
HTML_HEAD = ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
             '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
             '<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>'
             '<style>{css}</style></head><body><main>')
HTML_FOOT = ('<footer>Generated by K11 AI Python Code Eval. Deterministic scoring from Git objects and trusted test '
             'evidence; no LLM was used.</footer></main></body></html>\n')
HTML_FOOT_JUDGE = ('<footer>Generated by K11 AI Python Code Eval. The verdict is deterministic, from Git objects and '
                   'trusted test evidence. Only the advisory LLM review section was written by a model.</footer>'
                   '</main></body></html>\n')


def esc(value):
    return html.escape(str(value), quote=True)


def html_page(title, body, footer=HTML_FOOT):
    return HTML_HEAD.format(title=esc(title), css=HTML_CSS) + body + footer


def provenance_html(report):
    prov = report.get("provenance")
    if not prov:
        return ""
    state = "verified" if prov["verified"] else "MISMATCH"
    return (f'<div>Evidence manifest: {esc(state)} ({esc(prov["files"])} files)'
            + (" &middot; signed attestation verified" if prov.get("attested") else "") + '</div>')


def scorecard_html(report):
    """Render a self-contained HTML scorecard (no scripts or external assets)."""
    verdict, weight = report["verdict"], report["weight_passing"]
    pr = report.get("mode") == "pr"
    phases = PR_PHASES if pr else PHASES
    parts = [f'<h1>K11 AI Python Code Eval <span class="badge {esc(verdict)}">{esc(verdict)}</span></h1>',
             ('<p class="sub">PR mode: trusted base vs candidate (no reference fix).</p>' if pr else
              '<p class="sub">Did the patch fix the bug, and did it keep behavior that already worked?</p>'),
             '<section class="hero"><div><div class="big">' + esc(weight) + '/100</div>'
             '<div class="sub" style="margin:0">passing area weight. All five areas must pass.</div></div>'
             f'<div class="meter"><div class="bar"><span style="width:{max(0, min(100, int(weight)))}%"></span></div></div>'
             '<div>' + "".join(f'<div>{esc(phase.title())}: <code>{esc(sha or "none (patch did not apply)")}</code></div>'
                               for phase, sha in report["commits"].items()) + provenance_html(report) + '</div></section>',
             '']
    summary = report.get("verdict_summary")
    if summary:
        parts.append(f'<section class="verdict s-{esc(verdict)}"><h2>Verdict: {esc(summary["category_label"])}</h2>'
                     f'<p><strong>{esc(summary["outcome"])}.</strong> {esc(summary["reason"].rstrip("."))}.</p>'
                     + "".join(f"<p>{esc(text)}</p>" for text in (
                         "Secondary: " + "; ".join(summary["secondary"]) + "." if summary["secondary"] else "",
                         summary["not_a_defect"]) if text) +
                     f'<p><strong>Recommendation:</strong> {esc(summary["recommendation"])}</p>'
                     f'<p class="sub" style="margin:0">Confidence: {esc(summary["confidence"])}</p></section>')
    parts.append('<h2>Rubric</h2><div class="areas">')
    for item in report["areas"]:
        notes = "".join(f"<li>{esc(note)}</li>" for note in item["notes"])
        parts.append(f'<div class="area s-{esc(item["status"])}"><h3><span>{esc(item["name"])} ({esc(item["weight"])}%)</span>'
                     f'<span class="badge {esc(item["status"])}">{esc(item["status"])}</span></h3><ul>{notes}</ul></div>')
    parts.append('</div>')
    findings = report.get("annotations", [])
    if findings:
        parts.append('<h2>Findings</h2><table><tr><th>Level</th><th>Location</th><th>Rule</th><th>Message</th></tr>')
        for item in findings:
            where = esc(item.get("path", "")) + (f':{esc(item["line"])}' if item.get("line") else "")
            parts.append(f'<tr><td class="lvl-{esc(item.get("level", "warning"))}">{esc(item.get("level", "warning"))}</td>'
                         f'<td><code>{where}</code></td><td>{esc(item.get("rule", ""))}</td><td>{esc(item.get("message", ""))}</td></tr>')
        parts.append('</table>')
    if report.get("task_validation"):
        parts.append('<h2>Task validation</h2><table><tr><th>Check</th><th>Result</th></tr>' + "".join(
            f'<tr><td>{esc(item["check"])}</td><td class="v-{esc(item["status"])}">{esc(item["status"])}</td></tr>'
            for item in report["task_validation"]) + '</table>')
    perf = report.get("performance")
    if perf and perf.get("tests"):
        parts.append(f'<h2>Performance</h2><p class="sub">Fastest timed run per phase. Flagged above '
                     f'{perf["max_slowdown"]:g}x the reference ({esc(perf["mode"])}).</p><table><tr><th>Test</th>'
                     '<th class="num">Reference (s)</th><th class="num">Candidate (s)</th><th class="num">Slowdown</th></tr>'
                     + "".join(f'<tr><td><code>{esc(item["test"])}</code></td><td class="num">{item["reference_s"]:.4f}</td>'
                               f'<td class="num">{item["candidate_s"]:.4f}</td><td class="num '
                               f'{"lvl-warning" if item["flagged"] else ""}">{esc(item["slowdown"])}x</td></tr>'
                               for item in perf["tests"]) + '</table>')
    parts.append(('<h2>PR test evidence</h2>' if pr else '<h2>Required test evidence</h2>')
                 + '<table><tr><th>Test</th><th>Group</th>'
                 + "".join(f"<th>{esc(phase.title())}</th>" for phase in phases) + '</tr>')
    for item in report["test_comparisons"]:
        cells = "".join(f'<td class="o-{esc(item[phase])}">{esc(item[phase])}</td>' for phase in phases)
        parts.append(f'<tr><td><code>{esc(item["id"])}</code></td><td>{esc(item["group"])}</td>{cells}</tr>')
    parts.append('</table>')
    if pr and not report["test_comparisons"]:
        parts.append('<p class="sub">No changed or explicitly required test outcomes to list.</p>')
    for title, description, columns, rows in optional_rubric_tables(report):
        parts.append(f'<h2>{esc(title)}</h2><p class="sub">{esc(description)}</p><table><tr>'
                     + "".join(f'<th>{esc(column)}</th>' for column in columns) + '</tr>'
                     + "".join('<tr>' + "".join(f'<td>{esc(cell)}</td>' for cell in row) + '</tr>' for row in rows)
                     + '</table>')
    if report.get("failed_tests"):
        parts.append('<h2>Tests that did not pass on the candidate</h2><ul>'
                     + "".join(f"<li><code>{esc(test)}</code></li>" for test in report["failed_tests"]) + '</ul>')
    info = report.get("repo_map")
    if info:
        rows = [("Layout", info["layout"]), ("Python files", info["python_files"]), ("Test files", info["test_files"]),
                ("Requires Python", info["requires_python"] or "not declared")]
        rows += [(label, ", ".join(info[key]) or "none found") for label, key in (
            ("Docs", "docs"), ("Packaging", "packaging"), ("Dependencies", "dependencies"), ("Test config", "test_config"),
            ("conftest.py", "conftest"), ("CI", "ci"), ("Containers", "containers"))]
        rows.append(("Loosely pinned requirements", info["loose_requirement_pins"]))
        parts.append('<h2>Repository map</h2><table>' + "".join(
            f'<tr><th style="width:220px">{esc(label)}</th><td>{esc(value)}</td></tr>' for label, value in rows) + '</table>')
    if report.get("changed_paths"):
        parts.append(f'<h2>Changed paths ({len(report["changed_paths"])})</h2><ul>'
                     + "".join(f"<li><code>{esc(path)}</code></li>" for path in report["changed_paths"][:200]) + '</ul>')
    mutation = report.get("mutation")
    if mutation and mutation.get("mutants"):
        score_text = "n/a" if mutation["score"] is None else f"{mutation['score']:.0%}"
        parts.append(f'<h2>Mutation testing of the task\'s tests</h2><p class="sub">{esc(mutation["mode"])}: killed '
                     f'{mutation["killed"]}, survived {mutation["survived"]}, errors {mutation["errors"]}; score '
                     f'{esc(score_text)} (threshold {mutation["min_score"]:.0%}).</p>')
        if mutation["surviving"]:
            parts.append('<table><tr><th>File</th><th>Mutant</th><th>Operator</th></tr>' + "".join(
                f'<tr><td><code>{esc(item["path"])}</code></td><td>{esc(item["description"])}</td>'
                f'<td>{esc(item["operator"])}</td></tr>' for item in mutation["surviving"]) + '</table>')
    trace = trace_details(report)
    if trace:
        stats = trace["stats"]
        cells = (stats["commands"], stats["reads"], stats["edits"], stats["test_runs"], stats["passing_test_runs"],
                 TRI[stats["tested_after_last_edit"]], "yes" if stats["claimed_success"] else "no")
        parts.append(f'<h2>Agent trace audit</h2><p class="sub">{esc(trace["mode"])} mode, format {esc(trace["format"])}'
                     + (f', agent {esc(trace["agent"])}' if trace.get("agent") else "")
                     + (f', model {esc(trace["model"])}' if trace.get("model") else "") + '.</p><table><tr>'
                     + "".join(f'<th>{label}</th>' for label in ("Commands", "Reads", "Edits", "Test runs", "Passing",
                                                                 "Tested after last edit", "Claimed success"))
                     + '</tr><tr>' + "".join(f'<td>{esc(value)}</td>' for value in cells) + '</tr></table>')
        if trace["findings"]:
            parts.append('<table><tr><th>Severity</th><th>Rule</th><th>Step</th><th>Finding</th></tr>' + "".join(
                f'<tr><td>{esc(item["severity"])}</td><td><code>{esc(item["rule"])}</code></td>'
                f'<td class="num">{esc(item.get("step", ""))}</td><td>{esc(item["message"])}</td></tr>'
                for item in trace["findings"][:20]) + '</table>')
    judge = report.get("advisory_judge")
    if judge:
        parts.append('<h2>Advisory LLM review</h2><p class="sub">Written by a model. It does not change the verdict '
                     'or any area.</p>')
        if judge.get("skipped"):
            parts.append(f'<p>Skipped: {esc(judge["skipped"])}</p>')
        else:
            parts.append(f'<p>Model <code>{esc(judge["model"])}</code>: {esc(judge["summary"])}</p><table>'
                         '<tr><th>Criterion</th><th class="num">Score</th><th>Rationale</th></tr>' + "".join(
                             f'<tr><td>{esc(JUDGE_LABELS.get(key, key))}</td><td class="num">{esc(item["score"])}/5</td>'
                             f'<td>{esc(item["rationale"])}</td></tr>' for key, item in judge["scores"].items()) +
                         '</table>')
            if judge.get("concerns"):
                parts.append('<ul>' + "".join(f"<li>{esc(text)}</li>" for text in judge["concerns"]) + '</ul>')
            if judge.get("faster_alternatives"):
                parts.append('<h3>Faster alternatives</h3><table><tr><th>Slow pattern</th><th>Suggestion</th></tr>' + "".join(
                    f'<tr><td>{esc(item["issue"])}</td><td>{esc(item["suggestion"])}</td></tr>'
                    for item in judge["faster_alternatives"]) + '</table>')
    parts.append(f'<div class="note"><strong>Human review:</strong> {esc(report["manual_review"])}</div>')
    return html_page(f"K11 scorecard: {verdict}", "".join(parts),
                     HTML_FOOT_JUDGE if judge and not judge.get("skipped") else HTML_FOOT)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "policy", "evidence", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--mode", choices=MODES, default="benchmark")
    parser.add_argument("--reference", help="Full reference fix SHA (required only in benchmark mode).")
    parser.add_argument("--head", default="", help="Candidate commit. Leave empty to use the collector's applied patch.")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--trace", type=Path, help="Agent trace (k11 trace v1 JSONL or a Claude Code transcript) to audit.")
    parser.add_argument("--attested", action="store_true",
                        help="Record that the caller verified a signed attestation of manifest.json.")
    args = parser.parse_args(argv)
    try:
        if args.mode == "pr":
            require(args.head and not args.reference, "PR mode requires --head and does not accept --reference")
            require(not (args.evidence / "candidate.apply.json").exists(), "PR mode expects a candidate commit, not patch evidence")
        else:
            require(args.reference, "Benchmark mode requires --reference")
        record = read_apply(args.evidence)
        head = args.head
        if record and not record["applied"]:
            require(not head, "candidate.apply.json says the patch did not apply, but --head was given")
            report = not_applied_report(args.repo, args.policy, args.evidence, args.base, args.reference, record)
            if report.get("provenance"):
                report["provenance"]["attested"] = args.attested
        else:
            if not head:
                require(record is not None, "--head is required unless the evidence holds an applied candidate patch")
                head = record["commit"]
            report = evaluate(args.repo, args.policy, args.evidence, args.base, args.reference, head,
                              attested=args.attested, trace=args.trace, mode=args.mode)
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "scorecard.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        (args.output / "scorecard.md").write_text(markdown(report), encoding="utf-8")
        (args.output / "scorecard.html").write_text(scorecard_html(report), encoding="utf-8")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"AI Python Code Eval could not evaluate: {exc}", file=sys.stderr)
        return 2
    print(report["verdict"])
    if args.report_only or report["verdict"] == PASS:
        return 0
    return 1 if report["verdict"] == FAIL else 2


if __name__ == "__main__":
    raise SystemExit(main())
