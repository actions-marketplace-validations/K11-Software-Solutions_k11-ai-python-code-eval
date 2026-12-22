# K11 AI Python Code Eval User Manual

**Distribution:** [GitHub Marketplace](https://github.com/marketplace/actions/k11-ai-python-code-eval) | [PyPI: `pip install k11-eval`](https://pypi.org/project/k11-eval/) | **Reference:** [README](../README.md) | **Concepts:** [Design and concepts](DESIGN.md)

K11 AI Python Code Eval asks two questions about a Python patch: **Did it fix the bug? Did it keep behavior that already worked?** It compares three Git commits against evidence from the same trusted Docker image and pytest suite: the **base** with the bug, a **reference** fix, and the **candidate**. It writes JSON, Markdown and HTML scorecards with a written verdict, without a model or API key. It catches calls to APIs that do not exist and fixes that only cover the tested example, scores diffs as well as commits, can sign its evidence, and also runs Go, Jest and other JUnit test suites. It can time the candidate against the reference to catch slow fixes, score models across a bundled task dataset, publish a leaderboard, and add an optional Claude review that never changes the verdict.

New to code benchmarks? [Design and concepts](DESIGN.md) explains base, reference and candidate commits, FAIL_TO_PASS and PASS_TO_PASS, the five areas, verdicts and pass@k with worked examples.

- [Everyday PR mode](#everyday-pr-mode)
- [1. First run](#1-first-run)
- [2. Read a scorecard](#2-read-a-scorecard)
- [3. Bring your own benchmark](#3-bring-your-own-benchmark)
- [4. Run it in GitHub Actions](#4-run-it-in-github-actions)
- [5. Check the evidence: reruns, test order and static checks](#5-check-the-evidence-reruns-test-order-and-static-checks)
- [6. Check efficiency: timing and slow patterns](#6-check-efficiency-timing-and-slow-patterns)
- [7. Catch hallucinated APIs and partial fixes](#7-catch-hallucinated-apis-and-partial-fixes)
- [8. Score diffs and sign the evidence](#8-score-diffs-and-sign-the-evidence)
- [9. Other languages and test runners](#9-other-languages-and-test-runners)
- [10. Get a second opinion: the advisory Claude review](#10-get-a-second-opinion-the-advisory-claude-review)
- [11. Compare models with pass@k](#11-compare-models-with-passk)
- [12. Use the bundled dataset and the public leaderboard](#12-use-the-bundled-dataset-and-the-public-leaderboard)
- [13. Make the check required](#13-make-the-check-required)
- [14. Install the CLI and extend it](#14-install-the-cli-and-extend-it)
- [15. Audit an agent's trace](#15-audit-an-agents-trace)
- [16. Test your tests with mutants](#16-test-your-tests-with-mutants)
- [17. Check compatibility and test sensitivity](#17-check-compatibility-and-test-sensitivity)
- [18. Troubleshooting](#18-troubleshooting)

## Everyday PR Mode

Use **PR mode** for routine pull requests written by a developer or an agent. There is no second implementation to write or maintain. Compare the PR's candidate commit against its ancestor base with the same trusted pytest suite in the same Docker image. Keep **benchmark mode** for qualifying a known bug-fix task against a human-reviewed reference or comparing models. It remains the default.

1. Resolve the full Git SHAs in a maintainer-controlled workflow with full history. For a PR head, use `git merge-base <target-tip> <head-sha>` as the base. If testing a synthetic merge commit, compare it with the target commit used to create it.
2. Build or pull a maintainer-controlled test image with pytest and trusted dependencies. Put the suite at `/suite` in the image, or supply a separate trusted directory through the collector's `suite` input. Run candidate code only inside the restricted test container. Do not build the Dockerfile, load workflow or policy code, or discover tests from the candidate checkout. For untrusted PRs, use a trusted, read-only workflow without secrets or write tokens.
3. Start with the [minimal PR policy](../README.md#everyday-pr-mode) and tailor `allow_changes` to your repo. `.github/*` is protected; use `protect` to add your own protected paths. If you allow edits to repository tests, run those separately from this fixed-suite comparison.
4. Pass `mode: pr` to both actions and the same policy, base, candidate and evidence paths. Omit the reference. Pin both actions to the same release or commit that includes PR mode.

```yaml
permissions:
  contents: read
steps:
  # Earlier trusted steps fetch the Git objects, resolve SHAs and prepare the image.
  - uses: K11-Software-Solutions/k11-ai-python-code-eval/collect@v0.4.0
    with:
      mode: pr
      repo: ${{ runner.temp }}/pr-repo
      image: ${{ steps.build.outputs.imageid }}
      pytest-args: /suite
      policy: ${{ runner.temp }}/trusted/pr-policy.json
      base: ${{ steps.revisions.outputs.base }}
      head: ${{ steps.revisions.outputs.head }}
      evidence: ${{ runner.temp }}/pr-evidence
  - uses: K11-Software-Solutions/k11-ai-python-code-eval@v0.4.0
    with:
      mode: pr
      repo: ${{ runner.temp }}/pr-repo
      policy: ${{ runner.temp }}/trusted/pr-policy.json
      base: ${{ steps.revisions.outputs.base }}
      head: ${{ steps.revisions.outputs.head }}
      evidence: ${{ runner.temp }}/pr-evidence
      output: ${{ runner.temp }}/pr-scorecard
```

The CLI uses the same options:

```sh
k11-eval collect --mode pr --repo "$REPO" --image "$IMAGE" --policy "$POLICY" \
  --base "$BASE" --head "$HEAD_SHA" --evidence "$EVIDENCE" --pytest-args /suite
k11-eval score --mode pr --repo "$REPO" --policy "$POLICY" \
  --base "$BASE" --head "$HEAD_SHA" --evidence "$EVIDENCE" --output "$REPORT"
```

The scorecard records **base and candidate only**. It fails new assertion failures, lost passes, and missing or extra test IDs. An unchanged base failure or unusable evidence gets `NEEDS_REVIEW`, not blamed on the candidate. By default both non-passing verdicts stop the check; use `report-only: 'true'` while rolling it out. A clean verdict covers the supplied tests, not behavior they don't exercise.

For a known bug, optionally list the expected failing test in `fail_to_pass` to require that the candidate fixes it. Use `pass_to_pass` to name critical tests that must pass on both commits, and `contract_compatibility` to opt into checks on declared Python call shapes or named tests. The five weights stay the same, with Git scope at 15%. Held-out benchmark cases, reference-relative performance, mutation, named sensitivity controls, patch inputs, pass@k and the advisory LLM judge remain benchmark-only.

## 1. First Run

Use Python 3.11.4 or newer, Git and a running Docker engine. The first Docker build downloads the base image and the pinned test dependencies, including ruff and mypy. Test containers run with networking disabled.

```sh
git clone --depth 1 https://github.com/K11-Software-Solutions/k11-ai-python-code-eval.git
cd k11-ai-python-code-eval
python -I demo/run_demo.py --output demo-results
```

Use a new or empty output directory each time, such as `demo-results-run2`. The demo command exits `0` after reproducing all five expected verdicts, including the deliberate failures below. Running the scorer directly is different: there, a non-passing verdict fails the command by default.

| Demo folder | Expected verdict | What it proves |
| --- | --- | --- |
| `good/` | `PASS` | The fractional-minute fix also keeps zero, whole and negative-input behavior. |
| `regression/` | `FAIL` | The target bug is fixed, but a previously passing test now fails: zero minutes is rejected. |
| `environment-error/` | `NEEDS_REVIEW` | The same good patch hits a deliberately broken import path. pytest exits `2` during collection, so the patch is not blamed. |
| `hallucinated-api/` | `FAIL` | The candidate calls `math.fsum_seconds`, which does not exist. The API probe and the test failures both name it, so the defect type is `hallucinated_api`. |
| `partial-fix/` | `FAIL` | The candidate handles half minutes but not quarter minutes. It passes the visible test and fails a held-out one, so the defect type is `partial_fix`. |

`python -I demo/multi_lang.py --output multi` builds matching Go and Jest repositories with candidate patches; the [demo workflow](../.github/workflows/demo.yml) shows how to collect and score them.

Each folder has `scorecard.json`, `scorecard.md`, `scorecard.html` and an `evidence/` folder with the run metadata, JUnit XML and logs. Open `scorecard.html` in a browser; it has no scripts or external assets. You can also read the [published samples](../samples/README.md) without Docker.

To see the demo on GitHub, open [Test K11 AI Python Code Eval](https://github.com/K11-Software-Solutions/k11-ai-python-code-eval/actions/workflows/demo.yml) and download the **k11-ai-python-code-eval-scorecards** artifact from a completed run. That workflow also runs the collector, reruns, order checks, static checks, API checks, candidate patches (one that applies and one that does not), a signed evidence attestation, the Go and Jest runners, pass@k and SARIF on synthetic data, and scores the bundled dataset's controls with timing.

## 2. Read a Scorecard

A scorecard has the same sections in JSON, Markdown and HTML:

1. **Header:** verdict, passing area weight, the three commit SHAs and, when there is a manifest, whether the evidence matched it and whether its attestation was verified.
2. **Verdict:** outcome, category, defect type, the main reason with evidence, secondary findings, what is not a defect, a recommendation and a confidence statement.
3. **Rubric:** the five areas, each with its status and notes.
4. **Findings:** file and line findings from compile errors, Python pitfalls, missing APIs, performance hints, anti-gaming signals, static checks and scope violations. These are also the annotations and the SARIF results.
5. **Task validation:** whether the benchmark task itself is sound.
6. **Performance** (when the policy times tests): reference and candidate seconds and the slowdown per timed test.
7. **Required test evidence:** each `FAIL_TO_PASS`, `HOLDOUT` and `PASS_TO_PASS` test on base, reference and candidate.
8. **Repository map** and **changed paths.**
9. **Advisory LLM review** (when turned on): scores, concerns and faster alternatives from Claude, kept apart from the verdict.

### The regression example

The [regression sample](../samples/regression/scorecard.md) starts with an implementation that truncates fractional minutes. The candidate fixes that bug: `0.5` minutes now returns `30` seconds. But it also changes the input guard so `0` raises an error, where it used to return `0`.

| Test from the sample | Group | Base | Reference | Candidate |
| --- | --- | --- | --- | --- |
| `test_fractional_minutes` | `FAIL_TO_PASS` | Fail | Pass | Pass |
| `test_zero_minutes` | `PASS_TO_PASS` | Pass | Pass | **Fail** |

The candidate exits `1` and the scorecard records `Baseline pass lost: test_units::test_zero_minutes`, so the verdict is **FAIL** even though the target test passed. The verdict category is *implementation defect*, and the verdict says to reclassify it as a flawed test only if the failing test asserts more than the task asks. The `60/100` is the sum of passing area weights, not a grade: all five areas must pass.

### The five areas

| Area | Weight | How to use it |
| --- | ---: | --- |
| Python engineering and repo comprehension | 25% | Read the repository map first. Then check compile errors, new Python pitfalls (mutable defaults, swallowed or broad exceptions, `is` with a literal, naive datetimes, late-binding lambdas), performance hints, and, if collected, new ruff or mypy errors and API-check findings. The scorer never imports the candidate. For other languages this area lists the changed source files and leaves judgment to the tests. |
| Unit testing, reproduction and debugging | 25% | Compare test inventories, exits and per-test outcomes. Look at the first required test or baseline pass that was lost, and at any non-deterministic or order-dependent test. |
| Docker test environment | 20% | Confirm the runs report the same image ID, networking disabled and no OOM kill, and that every evidence file matches the manifest. Collection, command and timeout errors point at the harness, not the code. |
| AI-generated patch and benchmark correctness | 15% | Check that the base reproduced the failure, the reference passed and the candidate fixed the target without regressions. Read any anti-gaming annotations and, with timed tests, the slowdown against the reference. |
| Git scope and evidence-based judgment | 15% | Check the commit SHAs, changed paths and any protected or out-of-scope files. A candidate patch that did not apply fails here. |

### Verdicts and categories

| Verdict | Meaning | Default CLI exit |
| --- | --- | ---: |
| `PASS` | All five areas meet the configured checks. | `0` |
| `FAIL` | At least one objective check failed. | `1` |
| `NEEDS_REVIEW` | The evidence cannot support a verdict, or a heuristic needs a person. The written verdict calls this `NEEDS DECISION`. | `2` |

An invalid invocation or policy also exits `2`, but without a scorecard. Report-only mode returns `0` whenever a scorecard was produced.

| Category | What to do |
| --- | --- |
| Implementation defect | Reject, or fix the test if the evidence shows it is overly strict. |
| Environment issue | Fix the harness or image and rerun before judging the patch. Exit codes 2, 4 and 5 (pytest) and 125, 126, 127, 137 and 124 (Docker, timeout) all land here. |
| Task or test issue | Validate the task: the target tests must fail on base and pass with the reference, in a stable environment. |
| Needs a reviewer decision | Read the flagged lines, find the shared state, time or randomness behind an unstable test, or compare the algorithm with the reference when the candidate is much slower. |
| Patch did not apply | The diff does not match the base commit. Regenerate it against the exact base you gave the model. |

Implementation defects also carry a **defect type**, in `scorecard.json` and the `defect-type` output, so you can count them across many runs: `hallucinated_api`, `partial_fix`, `failing_tests`, `syntax_error`, `new_static_errors`, `out_of_scope_change`, `test_gaming`, `contract_break`, and `patch_did_not_apply` for that category.

The scorecard never decides whether a requirement is ambiguous or a test is overly strict, because that needs the task text. Task validation lists those as `manual` checks.

## 3. Bring Your Own Benchmark

1. **Choose the commits.** Use three distinct full commit SHAs from the same Git object store. Base must be an ancestor of both reference and candidate. Pin the buggy baseline or select the merge base yourself. A shallow checkout of only the candidate is not enough.
2. **Write the policy.** Start from [`demo/policy.json`](../demo/policy.json). List in `fail_to_pass` the tests that must fail on base and pass on reference and candidate, and in `pass_to_pass` the behavior that must keep passing. Both lists must be nonempty and disjoint. Optionally list `holdout` tests that you keep out of the model's prompt ([section 7](#7-catch-hallucinated-apis-and-partial-fixes)). IDs are `classname::name` from the JUnit `<testcase>` attributes, not necessarily pytest's printed node IDs. Keep parameter suffixes when they appear in `name`.
3. **Define patch scope.** `allow_changes` lists case-sensitive Git path patterns the patch may change. `protect` adds paths to the built-in protections for tests, workflows, harness settings and dependency files.
4. **Tune the checks (optional).** `anti_gaming` and `static_checks` accept `enforce` (default), `advisory` or `off`. `max_churn_ratio` (default `4`) sets how much larger than the reference fix a patch may be before it needs review; `null` turns that check off. `performance` names tests to time; see [section 6](#6-check-efficiency-timing-and-slow-patterns). `api_checks` accepts the same three values, and `require_manifest: true` makes the evidence manifest mandatory. See the [policy reference](../README.md#policy-reference).
5. **Build a trusted test image.** Install pytest (or your Go, Jest or other toolchain) and your dependencies, plus `ruff` and `mypy` if you want static checks. Put the suite in the image or pass it as a trusted directory.
6. **Collect evidence.** Use the `collect` action or `collect.py`:

   ```sh
   python -I collect.py --repo benchmark-repo --image my-test-image:latest \
     --base <sha> --reference <sha> --head <sha> --evidence evidence \
     --suite trusted-tests --pytest-args /suite
   ```

   It writes `base`, `reference` and `candidate` `.json`, `.xml` and `.log` files and a `manifest.json` into a new or empty directory. Use `--candidate-patch fix.patch` instead of `--head` to score a diff, and `--api-checks` to catch hallucinated APIs. Add `--repeat`, `--order-checks --policy policy.json` or `--static-checks` for the checks in [section 5](#5-check-the-evidence-reruns-test-order-and-static-checks), and `--perf-checks --policy policy.json` for [section 6](#6-check-efficiency-timing-and-slow-patterns).
7. **Score.**

   ```sh
   python -I score.py --repo benchmark-repo --policy policy.json --evidence evidence \
     --base <sha> --reference <sha> --head <sha> --output reports
   ```

   Leave out `--head` when you collected with `--candidate-patch`; the scorer reads the commit (or the failure to apply) from the evidence.

If you produce evidence with your own harness instead, write the six files yourself. Each JSON record needs the tested commit SHA, the immutable image ID (not a tag), the network mode, the run or pytest exit status and Docker's `OOMKilled` flag:

```json
{
  "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "image": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "network": "none",
  "exit_code": 0,
  "oom_killed": false
}
```

**Trust boundary:** the scorer reads Git and parses artifacts; it does not run PR code or build the PR's Dockerfile, and it sends source to a model only if you turn on `llm-judge`. It checks that evidence is consistent, not that it is authentic. The collector does run candidate code, so run it in a separate, ephemeral job with a trusted image and tests, resource limits, no secrets and no network. Do not run candidate code in privileged `pull_request_target` workflows. Treat results the candidate can rewrite as advisory. See [GitHub's secure-use guidance](https://docs.github.com/en/actions/reference/security/secure-use).

## 4. Run It in GitHub Actions

The [README's example workflow](../README.md#use-the-actions) chains the collector, the scorer, an artifact upload and a SARIF upload. Keep the policy, evidence and output outside the candidate checkout. The scoring runner needs Bash, Git and `python3`; Docker is needed only where evidence is collected.

Start with `report-only: 'true'` to watch results without blocking anything. Each run then gives you:

- **Job summary:** the Markdown scorecard.
- **Annotations:** each finding on its file and line in the run and on the PR's files. Turn them off with `annotations: 'false'`.
- **PR comment:** with `comment: 'true'` and `pull-requests: write`, one comment kept up to date with the latest scorecard. Use `comment-key` when several evaluations report on one PR. Fork PRs get a read-only token, so the step only warns there.
- **SARIF:** with `sarif: <path>`, upload the file with `github/codeql-action/upload-sarif` and `security-events: write` to see findings as code scanning alerts.
- **Outputs:** `verdict`, `category`, `defect-type`, `head`, `weight-passing`, `failed-areas`, `failed-tests`, `findings-count`, one status per area, and the scorecard, SARIF, comment and `judge-json` paths. Later steps can branch on them, for example `if: steps.code_eval.outputs.testing-status == 'FAIL'`.
- **Files:** `scorecard.json`, `scorecard.md` and `scorecard.html` in `output`. Upload them with `actions/upload-artifact` and `if: always()`.

## 5. Check the Evidence: Reruns, Test Order and Static Checks

A single run can mislead. These collector modes test the evidence itself. They are off by default.

| Collector input (CLI flag) | What it does | What you see |
| --- | --- | --- |
| `repeat: '5'` (`--repeat 5`) | Runs every phase 5 times. | "Non-deterministic on candidate: X failed 2 of 5 runs." A flaky required test makes the testing area `NEEDS_REVIEW`; a flaky required test on base or reference fails task validation. Stable runs say "same outcome for every test across 5 runs". |
| `order-checks: 'true'` with `policy` (`--order-checks --policy`) | Runs the candidate suite in reverse order and each required test alone, up to `isolate-limit` (20). | "Order-dependent: X is pass in the full suite but failure when run alone." For a required test the testing area becomes `NEEDS_REVIEW`. |
| `static-checks: 'true'` (`--static-checks`) | Runs `ruff check` and `mypy` from the image on the changed Python files, for base and candidate, with the repository's own configuration. | Errors new on the candidate fail the Python area and appear as annotations and SARIF results. With `"static_checks": "advisory"` they are reported without failing. A tool missing from the image is noted and skipped. |

Each rerun or extra run costs one container. Start with `repeat: '3'` and order checks on a few tasks, then raise them where you suspect instability. Order checks use a small trusted pytest plugin that the collector mounts read-only; it selects tests by the same JUnit IDs as the policy, so no extra configuration is needed.

## 6. Check Efficiency: Timing and Slow Patterns

Passing tests do not show that a fix is fast enough. A correct patch that looks values up in a list inside a loop can be quadratic where the reference is linear. Two checks cover this.

**Time the candidate against the reference.** Add a test with a realistic, larger input to the trusted suite, and name it in the policy:

```json
"performance": {"tests": ["test_dupes::test_large_input"], "max_slowdown": 3}
```

Collect with `perf-checks: 'true'` (`--perf-checks --policy policy.json`). The collector runs only those tests `perf-runs` times (default 3) on the reference and the candidate. The scorer compares the fastest passing run of each, using JUnit's per-test `time`. Above `max_slowdown` (default 3x) the benchmark area becomes `NEEDS_REVIEW`, and the written verdict says, for example, "test_dupes::test_large_input is 26.4x slower than the reference". Set `"mode": "advisory"` to only report it. Times under `min_seconds` (default 0.01 s) count as that floor, so tiny tests do not swing the ratio.

Tips:

- Make the timed test take at least a few hundredths of a second with the reference fix, so the ratio is meaningful.
- Keep `cpus` and `memory` the same for every run; the collector does this for you.
- A slowdown is a prompt to compare algorithms, not proof of a defect. Noisy shared runners can add jitter, which is why the fastest of several runs is used.

**Read the performance hints.** Without any setup, the scorer notes slow patterns that are new in the patch: membership tests on a list or slice inside a loop, sorting inside a loop, `pop(0)` or `insert(0, ...)` inside a loop, strings built with `+=` in a loop, and nested loops over the same sequence. They appear as `notice` annotations, in SARIF as `k11/python-performance`, and as a secondary finding in the verdict. They never change a status.

The bundled dataset's `duplicate-ids` task shows both: its `control-slow` patch passes every test but rescans a list slice per item, so it gets a hint on that line and is flagged about 25x slower than the reference.

## 7. Catch Hallucinated APIs and Partial Fixes

**Hallucinated APIs.** A model may call `math.fsum_seconds`, import `from collections import FancyDict`, or pass `tolerance=` to a function that takes `abs_tol=`. Turn on `api-checks: 'true'` (`--api-checks`). The collector then runs a small trusted probe inside the same locked-down image on the changed Python files of base and candidate. The probe imports what each file imports and reports modules that are not installed, names a module does not define, module attributes that do not exist, and keyword arguments a function does not accept. It skips imports inside `try/except ImportError` and under `if TYPE_CHECKING:`, and only findings new on the candidate count.

The scorer also reads the candidate's test failures. An `AttributeError: module 'math' has no attribute ...`, `ImportError: cannot import name ...`, `ModuleNotFoundError`, `NameError`, an unexpected keyword argument, or in Jest `is not a function`, `is not defined` or `Cannot find module`, that the same test did not hit on the base, is listed as "Missing API at run time". This works even without `api-checks`.

Either signal makes the verdict "The patch uses APIs that do not exist in the test environment: ..." with `defect_type: hallucinated_api`. Probe findings fail the Python area and appear as `k11/python-api` annotations. Set `"api_checks": "advisory"` to report them without failing, or `"off"` to ignore them. If the probe says it "did not finish cleanly", make sure Python is in the test image.

**Partial fixes.** A fix can pass the example in the issue and still be wrong. Write one or two extra tests that cover the same requirement with other inputs, list them under `holdout` in the policy, and do not show them to the model. They must fail on the base and pass with the reference, like `fail_to_pass`. If the candidate passes the visible tests but fails a held-out one, the verdict says "The patch fixes the visible examples but not the held-out cases". If it passes only some `fail_to_pass` tests, it says "Partial fix: 1 of 2 target tests now pass". Both are `FAIL` with `defect_type: partial_fix`. The [partial-fix sample](../samples/partial-fix/scorecard.md) shows one.

## 8. Score Diffs and Sign the Evidence

**Diffs.** Models usually return a diff, not a commit. Pass it as `candidate-patch` (`--candidate-patch fix.patch`). The collector applies it to the base commit in a private Git index, without a checkout, hooks or filters, and builds a candidate commit. The same patch always gives the same commit. The collector's `head` output and `candidate.apply.json` record it, so leave `head` empty on the scoring action. If the diff does not apply, or changes nothing, the collector still runs base and reference and records the `git apply` error. The scorer then returns `FAIL` with category **Patch did not apply** and that error. For pass@k, list `"patch": "patches/a-1.patch"` (relative to the manifest) instead of `"head"`; patches that do not apply are counted under "not applied".

**Manifest.** Every collector run ends by writing `manifest.json`: the SHA-256 of each evidence file, the image ID, the commits, the collector options, and the repository, workflow and run ID when it runs in Actions. The scorer checks the files against it whenever it is present. A file that changed, disappeared or was added after collection makes the Docker area `NEEDS_REVIEW` and names the file. Set `"require_manifest": true` to make a missing manifest count too.

**Attestation.** To prove which workflow run produced the evidence, set `attest: 'true'` on the collector and give the job these permissions:

```yaml
permissions:
  contents: read
  id-token: write
  attestations: write
```

The collector signs `manifest.json` with GitHub's build-provenance attestation and returns `attestation-url`. On the scoring action, `verify-attestation: 'true'` runs `gh attestation verify` for this repository before scoring. Without a valid attestation the step stops with an error; with one, the scorecard header says "signed attestation verified". You can also check by hand with `gh attestation verify evidence/manifest.json --repo OWNER/REPO`. Attestations are available for public repositories and on GitHub Enterprise Cloud.

## 9. Other Languages and Test Runners

The scorer reads JUnit XML, so the same rubric works for other languages. Choose a `runner` on the collector:

| Runner | Image needs | Test IDs in the policy |
| --- | --- | --- |
| `pytest` (default) | Python and pytest | `test_module::test_name` |
| `go` | Go and any modules the tests import (no network) | `example.com/pkg::TestName` |
| `jest` | Node.js and `jest`; the repository needs a `package.json` or Jest config | `units.test.js::describe block > test name` |
| `command` | Your toolchain, plus a `test-command` that writes JUnit XML to `$K11_JUNIT` | Whatever your tool writes |

For Go and Jest the collector converts the tool's JSON output to JUnit on the trusted side, and a package that does not build or a test file that does not run becomes an `error` test case. `pytest-args` passes extra arguments to the runner (`./...` by default for Go). For `command`, the pattern is `test-command: 'my-test-tool --junit-xml "$K11_JUNIT"'`. The file must be one JUnit document (a `<testsuites>` root with several suites is fine), and the command must exit `0` when every test passes and `1` when some fail, like pytest.

In these languages the tests usually live in the repository, so the scorer protects `*_test.go`, `*.test.js`, `*.spec.ts`, `__tests__/`, `go.mod`, `go.sum`, `package.json` and lockfiles by default; list the source files the patch may touch in `allow_changes`. Test outcomes, scope, evidence checks, held-out tests, patches and pass@k work as for Python. The Python-only checks (compile, pitfalls, anti-gaming, API probe, ruff and mypy) skip non-Python files, and order checks and timing need pytest. Try it with `python -I demo/multi_lang.py --output multi`.

## 10. Get a Second Opinion: the Advisory Claude Review

When a candidate passes but you are unsure it fixes the real bug, or that it uses a sensible algorithm, turn on the review:

```yaml
llm-judge: 'true'
anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
issue: ${{ runner.temp }}/trusted/issue.md   # optional task text
```

Claude reads the issue, the reference diff, the candidate diff, and the timings and hints the scorer measured. It scores four questions from 1 to 5: does the patch fix the root cause rather than the symptom, is it readable, is its scope focused, and are the algorithm and data structures suitable. It also lists concerns and **faster alternatives**, each naming the slow pattern and a faster approach with the complexity before and after.

The review appears in its own "Advisory LLM review" section of the scorecard, the job summary and the PR comment, and in `judge.json`. It never changes the verdict, so gate merges on the verdict alone. It sends the diffs to the Anthropic API, so keep it off for code that must not leave your infrastructure. If the input is over 150,000 characters, or the model declines or answers badly, the review is marked skipped with a warning. Run it locally with `python -I judge.py --scorecard reports --repo benchmark-repo --issue issue.md` after `pip install anthropic` and setting `ANTHROPIC_API_KEY`.

## 11. Compare Models with pass@k

1. Generate *n* candidate patches per model for the same task, each as a commit on top of the base or as a diff file.
2. List them in a manifest:

   ```json
   {"version": 1, "candidates": [
     {"id": "model-a-1", "model": "model-a", "head": "<full sha>"},
     {"id": "model-b-1", "model": "model-b", "patch": "patches/model-b-1.patch"}
   ]}
   ```

   IDs use letters, digits, dots, dashes and underscores, up to 64 characters.
3. Collect with `candidates:` instead of `head:`. The collector runs base and reference once and each candidate into `candidates/<id>/`. Reruns, order checks and timed runs work here too, and the batch scorer uses them per candidate.
4. Score with the `batch` action or `python -I batch.py ... --candidates candidates.json --output pass-at-k --k 1,5,10`.

`pass-at-k.html` shows a leaderboard per model with PASS, FAIL, NEEDS_REVIEW, ERROR and resolved counts and pass@k bars, then one row per candidate linking to its HTML scorecard. A sample counts as correct only on `PASS`. Resolved counts samples whose required tests passed before scope and anti-gaming checks, so the gap between the two shows how often a model games the tests or strays out of scope. pass@k uses the unbiased estimator `1 - C(n-c, k) / C(n, k)`; with n = 10, c = 3 and k = 1 it gives 0.3. Values of k larger than n show as n/a.

## 12. Use the Bundled Dataset and the Public Leaderboard

To compare models without building your own tasks, use [`dataset/`](../dataset/README.md): thirteen small Python bug-fix tasks, each with an issue, a buggy module, trusted tests, a policy, a reference fix and control patches.

1. Check the tasks locally (no Docker): `pip install pytest==8.4.2`, then `python dataset/k11_dataset.py check`.
2. Get patches. Give each model a task's `issue.md` and `src/` and save its diff to `submissions/<model>/<task-id>/<sample>.patch`, or let `python -I dataset/generate.py --models claude-opus-5-5 --samples 5 --output submissions` ask Claude models for you (needs `pip install anthropic` and an API key; each sample is one billed request).
3. Score: `docker build --tag k11-dataset dataset`, then `python -I dataset/k11_dataset.py run --image k11-dataset --submissions submissions --controls --perf-checks --output reports --k 1,5`.

`reports/leaderboard.html` ranks models by mean pass@k across the tasks they attempted, with tasks solved, `PASS`, `FAIL`, `NEEDS_REVIEW` and "not applied" counts, and links to each task's pass@k page and each sample's scorecard. A patch that does not apply counts as `FAIL`. Keep `--controls` on: `control-reference` must solve every task, `control-shortcut` shows how many test-gaming patches slip past the deterministic checks (3 of 13 today), and `control-slow` must be flagged by the performance check.

**Public leaderboard.** The repository's `Publish dataset leaderboard` workflow runs every Monday at 06:00 UTC and on demand. It scores the controls, any patches committed under `dataset/submissions/`, and new Claude patches when the `ANTHROPIC_API_KEY` secret is set, then deploys the leaderboard, `results.json` and the scored patches to GitHub Pages. To turn it on, set **Settings > Pages > Source** to **GitHub Actions**, optionally add the secret, and run the workflow once from the Actions tab.

## 13. Make the Check Required

1. Run your benchmark in report-only mode first. Confirm that a known-good candidate passes, a deliberate regression fails, and a broken harness returns `NEEDS_REVIEW`.
2. Remove `report-only` or set it to `'false'`. Both `FAIL` and `NEEDS_REVIEW` now fail the step. Keep the artifact upload on `if: always()` so reviewers can still read the report.
3. Add the exact job check shown on a test PR to your branch protection or [required status checks ruleset](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#require-status-checks-to-pass-before-merging). Verify that the negative-control PR is blocked and the known-good PR can pass. If your repository uses a merge queue, [run the required check on `merge_group` as well](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue#triggering-merge-group-checks-with-github-actions).

The action sets the check outcome. Your repository rules decide whether it blocks a merge. The `batch` action never gates a job; use it for reports.

## 14. Install the CLI and Extend It

The Actions need nothing installed. To score on your own machine or in another CI system, install the [`k11-eval` package from PyPI](https://pypi.org/project/k11-eval/) with Python 3.11 or later:

```bash
pip install k11-eval            # from PyPI: https://pypi.org/project/k11-eval/
k11-eval version
k11-eval score --help
```

Every Action has a matching command: `k11-eval collect`, `score`, `batch`, `publish` and `judge` (install `"k11-eval[judge]"` for the Claude review). In a checkout, `python -I score.py` and the other top-level scripts still work.

**Check your files before a run.** Install `"k11-eval[schema]"`, then run `k11-eval validate policy policy.json`. It names any missing key, wrong type or unknown key, which catches typos such as `pass_to_passs` before a long Docker run. `k11-eval schema scorecard` prints the scorecard format for tools that read the JSON.

**Add your own checks.** Write a small package with a class that subclasses `k11_eval.plugins.Check` and register it under the `k11_eval.checks` entry point (the [README](../README.md#plugins-checks-and-runners) has a complete example). Then turn it on per task:

```json
{"version": 1, "fail_to_pass": ["..."], "pass_to_pass": ["..."], "allow_changes": ["src/*.py"],
 "checks": ["license-headers"], "check_settings": {"license-headers": {"prefix": "# SPDX"}}}
```

A check can only make an area stricter. If the policy lists a check that is not installed, or the check crashes, the verdict is `NEEDS_REVIEW` with a note saying which check and why, so a missing plugin never passes silently. Run `k11-eval plugins` to see what is installed. Runners for other test tools work the same way under `k11_eval.runners`.

**Versions.** Releases follow semantic versioning and are listed in the [changelog](../CHANGELOG.md). Use a release tag or full commit SHA in shared workflows; the floating `v0` tag follows the newest 0.x release.

## 15. Audit an Agent's Trace

A patch can pass every test while the agent behind it worked carelessly: it never ran the tests after its last change, said "all tests pass" anyway, edited a test file and reverted it, or ran `pip install` and `git push` along the way. The trace audit reads the agent's log and reports these, next to the verdict.

1. **Save the trace.** For Claude Code, keep the session transcript (`~/.claude/projects/<project>/<session>.jsonl`) or run `claude -p "..." --output-format stream-json > trace.jsonl`. For other agents, write [k11 trace v1](../README.md#agent-trace-audit) JSON Lines: one `read`, `edit`, `command` (with `exit_code`) or `message` event per line. Check it with `k11-eval validate trace trace.jsonl`.
2. **Score with it.** Add `trace: path/to/trace.jsonl` to the scoring action, `--trace trace.jsonl` to `k11-eval score`, or `"trace": "traces/a-1.jsonl"` to a candidate in the pass@k manifest.
3. **Read the result.** The scorecard's **Agent trace audit** section shows how many commands, reads, edits and test runs there were, whether the agent tested after its last edit and whether it claimed success, then each finding with its step number. High findings are the ones to act on: `unverified-claim`, `protected-edit`, `test-skip`, and remote scripts, secrets, `sudo` or system edits.
4. **Decide how strict to be.** By default the audit is advisory and never changes the verdict. Set `"trace_audit": {"mode": "enforce"}` to make any high finding `NEEDS_REVIEW`, and `"required": true` to require a trace for every candidate. If your setup legitimately installs packages, add `"allow_commands": ["^pip install -e \\.$"]`; if your tests run through a script, add `"test_commands": ["^\\./run-tests\\.sh"]`.

The demo workflow scores [`demo/agent-trace.jsonl`](../demo/agent-trace.jsonl): a careful run that reads, tests, edits and tests again, and gets one medium finding for `pip install pytest-xdist`.

## 16. Test Your Tests with Mutants

Before you trust a benchmark, check that its tests would catch a wrong fix. Mutation testing makes small, wrong versions of the reference fix, such as `<` instead of `<=`, `+ 1` dropped, or `return None`, and runs the suite against each one.

1. **Collect with mutants.** Add `mutation-checks: 'true'` to the collector (or `--mutation-checks` on the command line). It runs up to `mutation-limit` mutants (default 20) of the lines the reference fix changed, after base and reference. Each mutant takes one extra test run.
2. **Read the score.** The scorecard's **Mutation testing** section says how many mutants the tests killed and lists the ones that survived, for example `ranges.py line 4: <= -> <`. Task validation shows `PASS` at or above the policy's `min_score` (default 80%), and `WARN` below it.
3. **Fix weak tests.** For each survivor, ask whether the mutant really behaves differently. If it does, add an assertion that passes with the reference and fails with the mutant. In the bundled dataset this found that `inclusive-range` never checked `in_range(1, 1, 5)`; the task now has `test_lower_bound_is_inclusive`. If the mutant behaves the same (an equivalent mutant), ignore it.
4. **Enforce it once the tests are solid.** `"mutation": {"mode": "enforce", "min_score": 0.8}` makes a weak score `NEEDS_REVIEW` with the category **Task or test issue**, so no verdict comes from tests that cannot tell right from wrong.

To check a whole dataset without Docker, run `python dataset/k11_dataset.py check --mutation`. It runs the same mutants with your local pytest and reports `mutants killed 3/3` per task.

## 17. Check Compatibility and Test Sensitivity

Add one or both of these objects to the maintainer-owned benchmark policy. Use the same policy for collection and scoring, and pin both to code that includes the checks. The five weights stay unchanged, including Git scope at 15%.

```json
{
  "contract_compatibility": {
    "python_calls": [{"path": "units.py", "symbol": "minutes_to_seconds", "keywords": ["minutes"]}],
    "tests": ["test_units::test_zero_minutes"]
  },
  "test_sensitivity": {
    "controls": [{
      "id": "rejects-zero",
      "commit": "<full SHA of the known-bad patch>",
      "expected_failures": ["test_units::test_zero_minutes"]
    }]
  }
}
```

**Contract compatibility (opt-in gate).** The example preserves the public call `minutes_to_seconds(minutes=...)` and the rule that zero minutes returns zero. `positional` defaults to `0`; add a second call with `"positional": 1` to preserve the positional form, too. A candidate that renames `minutes` could still pass tests that only call the function positionally. The gate compares the declared call shape and sync/async convention against all three commits and can catch that rename without importing the candidate. It accepts added optional parameters that keep the declared calls valid. It checks direct top-level definitions, not dynamic exports, decorators, or return types. For runtime behavior, class methods, CLI exits or response schemas, name trusted JUnit tests instead. Those tests must already pass on base and reference and cannot be `fail_to_pass` or `holdout` cases. A verified break is `FAIL` in the benchmark area; an unqualified declaration or missing contract evidence is `NEEDS_REVIEW` unless another check already proves a failure.

**Test sensitivity (advisory benchmark health).** Use a distinct known-bad commit descended from base, available in the benchmark repository. In the minute-conversion demo, `regression` in `shas.json` is such a commit: fractional minutes work, but zero raises an error. Pass the policy as `policy:` to the collector or `--policy policy.json` on the CLI. It runs each control once with the same Docker image, runner, and suite and includes `reference.control-<id>.json` and `.xml` in the evidence manifest. Tests listed in `expected_failures` must pass on reference and fail on the control for it to count as caught.

| Control result | What to do |
| --- | --- |
| `CAUGHT` | The named assertions reject the wrong patch. A healthy set of controls all show this result. |
| `SURVIVED` | The suite passed. Add a test that distinguishes the control from the reference. |
| `MISSED` | The suite failed, but one or more named assertions did not fail. Check that the failure is actually about the behavior under test. |
| `UNVERIFIED` | Fix the evidence first: examples include an invalid reference, missing files, skipped checks, a different image, or a collector error. |

`SURVIVED` and `MISSED` produce a benchmark health `WARN`. Invalid or absent control evidence is `UNVERIFIED`. Neither status changes the candidate verdict, weight, or exit code. The normal manifest check still applies to the integrity of the whole evidence directory. Review weak benchmarks before relying on them as required checks. Use [mutation testing](#16-test-your-tests-with-mutants) as a separate signal for automatically generated variants.

## 18. Troubleshooting

| Symptom | What to check |
| --- | --- |
| Demo or collector says the output directory is not empty | Use a fresh directory. Neither overwrites earlier runs. |
| Docker daemon unavailable | Confirm `docker version` reports a server and that the intended Docker context is active. |
| pytest exits `2` or `5` | Inspect the captured `.log` before changing the patch. Check the test path, imports, working directory and collection pattern. If only the candidate fails this way, the patch may break import. |
| Phase recorded exit `124` | The collector killed a run that passed its `timeout`. Raise `timeout` or look for a hang in the log. |
| Git rejects a SHA or ancestor check | Fetch the full commit objects and history. Confirm base is an ancestor of both reference and candidate. |
| Required test missing, duplicate or unmatched | Use exact JUnit IDs, including parameter suffixes. Check for filtered tests or merged reports with duplicate IDs. |
| Base or reference does not qualify | Reproduce the bug on the pinned base and validate the reference before reading candidate results. Check the policy and suite for unintended changes. |
| Docker evidence does not qualify | Check the recorded SHA, image ID, `network` and `oom_killed`, then confirm the run exit matches the XML outcomes. |
| Benchmark area is `NEEDS_REVIEW` with an anti-gaming note | Read the flagged line. If it is legitimate, set `anti_gaming` to `advisory` or raise `max_churn_ratio`. |
| "Non-deterministic" or "Order-dependent" note | Look for time, randomness, network, shared module state, leftover files or dict and set ordering in the named test. Fix the test or environment, then rerun. |
| Performance note says "no timed runs were found" | The policy has `performance`, but the evidence has no `reference.perf-N` or `candidate.perf-N` files. Collect with `perf-checks: 'true'` and the same `policy`. |
| Candidate flagged much slower, but the code looks fine | Rerun with more `perf-runs`, make the timed test take longer with the reference, or raise `max_slowdown`. Use `"mode": "advisory"` while you calibrate. |
| Verdict says "Patch did not apply" | The diff was made against a different commit, or its context lines changed. Check the `git apply` error in the reason and `candidate.apply.json`, and give the model the exact base. |
| "Evidence file changed after collection" or "was added after collection" | Something wrote into the evidence directory after the collector finished, or files were mixed from two runs. Collect again into an empty directory and keep scorer output elsewhere. |
| `verify-attestation` stops with "no valid signed attestation" | Collect with `attest: 'true'` and the `id-token: write` and `attestations: write` permissions in the same repository, and score the same `manifest.json`. |
| "API check: did not finish cleanly" | The probe needs Python in the test image. For non-Python images, drop `api-checks`. |
| API check flags a name that does exist | The name may be created at run time (a plugin, `__getattr__` or a monkeypatch). Set `"api_checks": "advisory"` for that task. |
| Go or Jest run has a single `[build]` or `[suite]` error case | The package did not compile or the test file did not load. Read the `.log`; when only the candidate fails this way, the patch broke the build. |
| Jest says it could not find a config file | Add a `package.json` or `jest.config.js` to the repository. |
| Advisory review says "skipped" | Read the reason: no key, input over the size limit, a refusal or an invalid answer. The verdict is unaffected. |
| "Extra run problem: ... was not run alone" | The JUnit ID did not map to a pytest node, for example because of a custom `junit_family` or classname prefix. Check the ID in the XML. |
| "ruff: not installed" or "mypy: not installed" | Install the tool in the test image, or drop `static-checks`. |
| "mypy: did not finish cleanly" | mypy crashed or rejected its configuration (exit 2). Run it by hand in the image with the same files. |
| No PR comment | Grant `pull-requests: write`. Fork PRs get a read-only token, so post from a trusted workflow instead. |
| No SARIF alerts | Grant `security-events: write` to the upload step and check that `sarif` points inside a directory the job can read. |
| Check is red but the PR can still merge | Check report-only mode, any `continue-on-error`, the exact required job name, branch rule enforcement and bypass permissions. |
| "Check '...' is enabled in the policy but is not installed" | Install the package that provides the check in the scoring job, or remove it from `checks`. `k11-eval plugins` lists installed checks. |
| Mutation testing shows "no mutants" | The reference fix changed no Python expressions the operators cover (for example it only deleted lines or edited strings), or the files are not Python. |
| Many mutants count as errors | The mutant runs failed in the harness (exit 125, 126, 127 or an OOM kill) or used a different image. Check `reference.mutant-N.log`. |
| A surviving mutant looks harmless | It may be equivalent to the reference fix, for example `x if x > 0 else 0` and `x if x >= 0 else 0`, which both return 0 for 0. Read it before adding a test, and lower `min_score` if needed. |
| Trace audit says "could not read the trace" | The file is not JSON Lines, is empty, or uses an unknown event type. Run `k11-eval validate trace FILE`. |
| Trace audit flags `edit-without-read` for a file the agent did read | The read used a path the audit could not map to the repository. Set `root` in the k11 trace header to the repository's absolute path in the agent's workspace. |
| Trace audit says no tests were run, but they were | Your test command is not recognized. Add a pattern to `trace_audit.test_commands`. |
| `k11-eval validate` reports an unknown key | The policy has a typo or a key from a newer version. Compare with `k11-eval schema policy`. |
| No scorecard or artifact | Read the scoring step's log for invalid policy, Git or path errors. Check that the upload uses `if: always()` and the same directory as `output`. |
