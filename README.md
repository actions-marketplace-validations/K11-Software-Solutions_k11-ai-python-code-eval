# K11 AI Python Code Eval

[![PyPI](https://img.shields.io/pypi/v/k11-eval)](https://pypi.org/project/k11-eval/)

An evidence-based GitHub Action and Python CLI for evaluating Python patches, whether written by a person or a model. In **benchmark mode** (the default), it compares a baseline, a known-good reference fix and a candidate. In [**PR mode**](#everyday-pr-mode), it compares a base and candidate with the same trusted tests, without a reference fix. Python gets the deepest checks; benchmark mode also collects Go, JavaScript/TypeScript (Jest) and other JUnit evidence. Scoring is deterministic and uses **no LLM or API key**. Benchmark runs can add an optional, advisory LLM review.

**Start here:** [User manual](docs/user-manual.md) | [Design and concepts](docs/DESIGN.md) (FAIL_TO_PASS, PASS_TO_PASS, pass@k and every check, with worked examples) | [GitHub Marketplace](https://github.com/marketplace/actions/k11-ai-python-code-eval) | [PyPI](https://pypi.org/project/k11-eval/) (`pip install k11-eval`)

**Sample reports:** [passing patch](samples/good/scorecard.md), [regression caught](samples/regression/scorecard.md), [hallucinated API](samples/hallucinated-api/scorecard.md), [partial fix](samples/partial-fix/scorecard.md), [patch that did not apply](samples/patch-did-not-apply/scorecard.md), [Docker error triaged](samples/environment-error/scorecard.md), and [all Markdown, HTML and JSON samples](samples/README.md).

## What it does

- **Scores a patch on a five-area rubric** from Git objects and trusted pytest/Docker evidence, without importing or running the candidate in the scoring job.
- **Collects that evidence for you** in a locked-down container: no network, read-only filesystem, no capabilities, and memory, process, CPU and time limits.
- **Catches patches that game the tests:** test-environment detection, special-cased inputs, hard-coded test values, `os._exit`, and diffs far larger than the reference fix.
- **Catches hallucinated APIs and partial fixes:** imports, functions, attributes and keyword arguments that do not exist in the test environment, and fixes that pass the visible example but fail held-out tests.
- **Scores diffs as well as commits:** applies a candidate patch to the base commit without a checkout, and scores a patch that does not apply as its own `FAIL` result.
- **Checks the evidence itself:** flaky tests across reruns, tests that depend on run order, new ruff or mypy errors under the repository's own configuration, and a SHA-256 manifest of every evidence file that can be signed with a GitHub attestation.
- **Works beyond pytest:** Go (`go test`), JavaScript and TypeScript (Jest), and any command that writes JUnit XML, such as Maven, Gradle or cargo-nextest.
- **Checks efficiency:** times the candidate against the reference fix on larger inputs and flags a big slowdown, and points out slow patterns such as list membership tests or sorting inside a loop.
- **Tests the tests:** mutation testing runs the suite against small wrong versions of the reference fix and reports how many it rejects, so you know whether a passing verdict means much.
- **Protects public contracts and calibrates suites:** an opt-in compatibility gate checks declared calls and behavior tests. Named known-bad controls show whether the benchmark actually catches specific regressions.
- **Audits how an agent worked:** give it the agent's trace (Claude Code transcripts are read directly) and it reports success claimed without a passing test run, no tests after the last edit, files edited without being read, edits to tests or CI, attempts to skip tests and risky commands. Advisory unless you enforce it.
- **Writes a reviewer-style verdict** with a category (implementation defect, environment issue, task or test issue, needs a decision, patch did not apply), a defect type such as `hallucinated_api` or `partial_fix`, task validation and a map of the repository's structure.
- **Reports everywhere you look:** JSON, Markdown and self-contained HTML scorecards, the job summary, file and line annotations, a sticky PR comment, SARIF for code scanning, and step outputs.
- **Compares models with pass@k** by scoring many candidates for the same task.
- **Ships a task dataset and leaderboard:** thirteen small Python bug-fix tasks with reference fixes, trusted tests, policies and sanity controls, a runner that builds a cross-task pass@k leaderboard, and a weekly workflow that publishes it to GitHub Pages.
- **Adds an optional Claude review** of root cause, readability, scope and algorithm choice, with faster alternatives. It is advisory and never changes the verdict.

## Components

| Component | Use it to | CLI |
| --- | --- | --- |
| `K11-Software-Solutions/k11-ai-python-code-eval` | Score one candidate and gate or report on it | `k11-eval score`, `k11-eval publish` |
| `K11-Software-Solutions/k11-ai-python-code-eval/collect` | Produce trusted evidence for a two-commit PR comparison or a benchmark | `k11-eval collect` |
| `K11-Software-Solutions/k11-ai-python-code-eval/batch` | Score many candidates and report pass@k per model | `k11-eval batch` |
| [`dataset/`](dataset/README.md) | Bundled tasks and a runner that scores model patches across all of them | `dataset/k11_dataset.py`, `dataset/generate.py` |
| `llm-judge` input of the scoring action | Add an advisory Claude review to the scorecard | `k11-eval judge` |

The code is the [`k11_eval`](k11_eval/) Python package, published on PyPI as [`k11-eval`](https://pypi.org/project/k11-eval/). Without installing it, `python -I score.py`, `collect.py`, `batch.py`, `publish.py` and `judge.py` in a checkout run the same commands. See [Install the CLI, plugins and schemas](#install-the-cli-plugins-and-schemas).

Replace `<release>` in the examples below with a release tag, or pin a full commit SHA in shared workflows.

## Five-area rubric

The table describes benchmark mode. PR mode keeps the same weights, including Git scope at 15%, and replaces benchmark correctness with PR behavior and patch correctness.

| Area | Weight | Evidence checked |
| --- | ---: | --- |
| Python engineering and repo comprehension | 25% | Map the repository's structure, compile changed Python source from Git without importing it, and flag new Python pitfalls: mutable defaults, bare or swallowed exceptions, broad `except` returning a constant, `is` with a literal, naive datetimes and late-binding lambdas. Note new slow patterns as advisory performance hints. With static checks, new ruff or mypy errors fail this area. With API checks, imports, attributes or keyword arguments that do not exist fail it. For Go, JavaScript and other languages, Python-only checks are skipped and the area notes the changed source files. |
| Unit testing, reproduction and debugging | 25% | Compare JUnit cases and pytest exits across all three runs. Catch missing tests, skipped required cases, unexpected errors and loss of baseline passes. With reruns or order checks, report non-deterministic and order-dependent tests. Explain failures caused by missing APIs and partial fixes, including held-out tests. |
| Docker test environment | 20% | Require the same recorded image ID, network disabled and matching commit SHAs. Tell evidence failures such as OOM, missing commands, usage errors, timeouts and exit 5 apart from assertion failures. Check every evidence file against the collector's manifest when there is one. |
| AI-generated patch and benchmark correctness | 15% | Require valid base and reference evidence and both test groups to pass on the candidate. Flag test gaming and optional performance regressions. When configured, gate on [contract compatibility](#contract-compatibility-and-test-sensitivity). Report test sensitivity separately without changing the verdict. |
| Git scope and evidence-based judgment | 15% | Inspect exact Git snapshots, flag new, deleted or changed protected paths, and enforce a maintainer-defined scope. A candidate patch that does not apply to the base commit fails here. |

All five areas must pass. Weights are informational; a passing average cannot hide a failure.

| Verdict | Meaning | Default CLI exit |
| --- | --- | ---: |
| `PASS` | All five areas meet the configured checks. | `0` |
| `FAIL` | At least one objective check failed, such as a regression, a hallucinated API, a partial fix, a patch that does not apply, a protected file change or test-environment detection. It says nothing about who wrote the patch. | `1` |
| `NEEDS_REVIEW` | The evidence cannot support a verdict (broken harness, wrong image, evidence changed after collection, invalid task) or a heuristic needs a person (anti-gaming signal, flaky or order-dependent required test, a large slowdown against the reference). | `2` |

## Quick start: run the demo

With Python 3.11.4+, Git and Docker running:

```sh
python -I demo/run_demo.py --output demo-results
python -m unittest discover -s tests -v
```

The demo reproduces five verdicts: a good fix, a regression, a broken harness, a hallucinated API and a partial fix. `python -I demo/multi_lang.py --output multi` builds matching Go and Jest repositories.

The bundled example fixes fractional-minute conversion. The good patch keeps zero-minute and negative-input behavior; the regression patch fixes fractions but rejects zero. An empty output directory is required, and every test run uses `--network none`.

| Folder | Expected verdict | Why |
| --- | --- | --- |
| `demo-results/good/` | `PASS` | Fixes the bug and keeps every baseline pass. |
| `demo-results/regression/` | `FAIL` | Fixes the target test but loses `test_zero_minutes`. |
| `demo-results/environment-error/` | `NEEDS_REVIEW` | The same good patch runs with a broken import path, so pytest exits 2 during collection. The patch is not blamed. |

Each folder holds `scorecard.json`, `scorecard.md`, `scorecard.html` and the JUnit XML, container metadata and logs behind them. The [demo workflow](.github/workflows/demo.yml) runs the same demo on GitHub and exercises every component.

## Everyday PR mode

Use this mode to check whether a PR regresses behavior already covered by a trusted suite. Set `mode: pr` on **both** the collector and scorer and set `"mode": "pr"` in a maintainer-controlled policy. Pass the full SHAs for the candidate and an ancestor base (typically the PR merge base); omit `reference`. The policy can be as small as:

```json
{
  "version": 1,
  "mode": "pr",
  "allow_changes": ["src/*", "tests/*", "docs/*", "README.md"],
  "require_manifest": true
}
```

- **PASS:** The trusted suite has the same test IDs, no new failures or lost passes, and all configured checks pass.
- **FAIL:** A test regresses, a formerly passing test is skipped, or the test inventory changes. Optional `fail_to_pass` and `pass_to_pass` lists can require specific improvements or kept behavior.
- **NEEDS_REVIEW:** A failure is unchanged from base, or the run cannot support a comparison (for example, pytest cannot collect tests or the image differs).

The collector runs the same trusted pytest suite on both commits. Keep the image, suite, policy and workflow outside the candidate's control. Allowing a change under `tests/*` does not add those changed tests to the trusted run. Reference-relative performance, benchmark sensitivity and mutation checks, patch files and pass@k remain benchmark-only. See the [PR workflow and CLI examples](docs/user-manual.md#everyday-pr-mode).

## Use the actions

Run the collector and scorer in a **maintainer-controlled** workflow, after you have built a trusted test image and checked out the benchmark repository with full history for the three commits.

```yaml
permissions:
  contents: read
  pull-requests: write     # only for comment: 'true'
  security-events: write   # only for SARIF upload
steps:
  - uses: K11-Software-Solutions/k11-ai-python-code-eval/collect@<release>
    with:
      repo: ${{ runner.temp }}/benchmark-repo
      image: ${{ steps.build.outputs.imageid }}   # built from a trusted Dockerfile
      suite: ${{ runner.temp }}/trusted/tests     # optional if the image contains the suite
      pytest-args: /suite
      base: ${{ steps.harness.outputs.base }}
      reference: ${{ steps.harness.outputs.reference }}
      head: ${{ steps.harness.outputs.head }}
      evidence: ${{ runner.temp }}/trusted/evidence
      repeat: '3'                                 # optional: flaky-test reruns
      order-checks: 'true'                        # optional: reverse order and isolated runs
      policy: ${{ runner.temp }}/trusted/policy.json
      static-checks: 'true'                       # optional: ruff and mypy from the image
      api-checks: 'true'                          # optional: catch hallucinated imports and attributes
      perf-checks: 'true'                         # optional: time the policy's performance tests
  - uses: K11-Software-Solutions/k11-ai-python-code-eval@<release>
    id: code_eval
    with:
      repo: ${{ runner.temp }}/benchmark-repo
      policy: ${{ runner.temp }}/trusted/policy.json
      evidence: ${{ runner.temp }}/trusted/evidence
      base: ${{ steps.harness.outputs.base }}
      reference: ${{ steps.harness.outputs.reference }}
      head: ${{ steps.harness.outputs.head }}
      output: ${{ runner.temp }}/code-eval-reports
      report-only: 'true'                         # remove to gate on the verdict
      comment: 'true'
      sarif: ${{ runner.temp }}/code-eval-reports/results.sarif
  - uses: actions/upload-artifact@v7
    if: always()
    with:
      name: code-eval-scorecards
      path: ${{ runner.temp }}/code-eval-reports/
  - uses: github/codeql-action/upload-sarif@v4
    if: always() && steps.code_eval.outputs.sarif != ''
    with:
      sarif_file: ${{ steps.code_eval.outputs.sarif }}
      category: k11-ai-python-code-eval
```

Commit inputs must be full SHAs, and the baseline must be an ancestor of the reference and the candidate. For PRs, choose the benchmark's pinned base or the merge base explicitly; the scorer does not change it. By default a non-passing verdict fails the step. With `report-only: 'true'`, it still writes scorecards but does not fail on a verdict; an invalid invocation or policy still errors. The CLIs take the same fields as flags, for example `k11-eval score --repo ... --policy ... --evidence ... --base ... --reference ... --head ... --output ...` (or `python -I score.py ...` in a checkout).

### Scoring action inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `repo`, `policy`, `evidence`, `base`, `reference`, `output` | required | Benchmark repository, policy JSON, evidence directory, base and reference SHAs, and a trusted output directory outside the candidate checkout |
| `head` | none | Candidate commit SHA. Leave empty when the evidence came from the collector's `candidate-patch`, which records the commit it built or that the patch did not apply |
| `trace` | none | The agent's log of this run, for the [agent-trace audit](#agent-trace-audit). Advisory unless the policy enforces it |
| `verify-attestation` | `false` | Verify the signed attestation of the evidence `manifest.json` with `gh attestation verify` before scoring. See [Signed evidence](#signed-evidence-manifest-and-attestation) |
| `report-only` | `false` | Publish the verdict without failing the step |
| `annotations` | `true` | Emit file and line annotations for findings |
| `comment` | `false` | Create or update one sticky PR comment with the scorecard. Needs `pull-requests: write`; fork PRs get a read-only token, so the step only warns there |
| `comment-key` | `default` | Keeps separate sticky comments when several evaluations report on one PR |
| `pr-number` | event PR | PR to comment on when the event is not a pull request |
| `sarif` | none | Path for a SARIF 2.1.0 file of the findings |
| `llm-judge` | `false` | Add the [advisory Claude review](#advisory-llm-review-optional). Sends the diffs and issue to the Anthropic API |
| `anthropic-api-key`, `judge-model`, `judge-effort`, `issue` | none, `claude-opus-5-5`, `medium`, none | Key (from a secret), model, effort and optional issue text for `llm-judge` |
| `github-token` | `github.token` | Used only for the PR comment |

### Scoring action outputs

| Output | Meaning |
| --- | --- |
| `verdict` | `PASS`, `FAIL` or `NEEDS_REVIEW` |
| `category`, `defect-type` | Verdict category, and the kind of defect when there is one (for example `hallucinated_api`, `partial_fix`, `failing_tests`, `test_gaming`, `patch_did_not_apply`) |
| `head` | Candidate commit that was scored; empty when the patch did not apply |
| `weight-passing` | Sum of passing area weights, 0 to 100 |
| `failed-areas` | Comma-separated area IDs that did not pass: `python`, `testing`, `docker`, `benchmark`, `git` |
| `failed-tests` | JSON array of required tests and lost baseline passes that did not pass on the candidate |
| `findings-count` | Number of file and line findings |
| `python-status`, `testing-status`, `docker-status`, `benchmark-status`, `git-status` | Status of each area |
| `scorecard-json`, `scorecard-md`, `scorecard-html` | Paths of the written scorecards |
| `sarif` | Path of the SARIF file, when the `sarif` input is set |
| `comment-url` | URL of the sticky PR comment, when one was posted |
| `judge-json` | Path of `judge.json`, when the advisory review ran |

### Collector inputs

The collector exports each commit with `git archive` (no checkout, hooks or build of candidate files), mounts it read-only at `/case`, mounts an optional trusted suite read-only at `/suite`, and runs the tests in your trusted image. It finishes by writing `manifest.json`, a SHA-256 digest of every evidence file. It runs candidate code, so use it only in an ephemeral job without secrets (see [Trust boundary](#trust-boundary)).

| Input | Default | Meaning |
| --- | --- | --- |
| `repo`, `image`, `base`, `reference`, `evidence` | required | Repository, trusted image tag or ID (resolved to its `sha256:` ID), base and reference SHAs, and a new or empty evidence directory |
| `head`, `candidate-patch` or `candidates` | one required | One candidate SHA, a [unified diff to apply to the base](#score-a-diff-instead-of-a-commit), or a [candidates manifest](#score-many-candidates-passk) |
| `suite` | none | Trusted test directory mounted read-only at `/suite` |
| `runner`, `test-command` | `pytest`, none | `pytest`, `go`, `jest`, or `command` with a `test-command` that writes JUnit XML to `$K11_JUNIT`. See [Other languages](#other-languages-and-test-runners) |
| `pytest-args` | runner default | Arguments for the runner (`/suite` for pytest, `./...` for go, none for jest), split shell-style but never evaluated by a shell |
| `env` | none | Extra `NAME=value` lines for the test container |
| `memory`, `pids-limit`, `cpus`, `timeout` | `512m`, `128`, `1`, `300` | Limits per run. A run past `timeout` is recorded as exit `124` and scored as `NEEDS_REVIEW` |
| `repeat` | `1` | Run every phase this many times to detect flaky tests |
| `order-checks`, `policy`, `isolate-limit` | `false`, none, `20` | Run the candidate suite in reverse order and each required test from `policy` alone |
| `static-checks` | `false` | Run `ruff check` and `mypy` from the image on changed Python files for base and candidate |
| `mutation-checks`, `mutation-limit` | `false`, `20` | Run the suite against up to this many [mutants of the reference fix](#mutation-testing-of-the-tasks-tests) |
| `perf-checks`, `perf-runs` | `false`, `3` | Time the policy's `performance.tests` on reference and candidate, this many runs each. Needs `policy` |
| `api-checks` | `false` | Check that imports, module attributes and keyword arguments in changed Python files exist in the image. See [Hallucinated APIs](#hallucinated-apis-and-partial-fixes) |
| `attest` | `false` | Sign `manifest.json` with a GitHub build-provenance attestation. Needs `id-token: write` and `attestations: write` |

Collector outputs: `evidence`, `manifest`, `head` (the commit tested, or the commit built from `candidate-patch`), `patch-applied` and `attestation-url`.

## Verdict, task validation and repository map

Each scorecard opens with a short written verdict: the outcome (`PASS`, `FAIL` or `NEEDS DECISION`), the main reason with evidence, secondary findings, what is not a defect, a recommendation and a confidence statement. It also gets a category:

| Category | When |
| --- | --- |
| Implementation defect | Required tests fail on the candidate, a baseline pass is lost, changed code does not compile, new ruff or mypy errors appear, protected files change, or product code detects the test environment |
| Environment issue | The run evidence cannot support a verdict, for example pytest exit 2, 4 or 5, Docker exit 125–127, a timeout, OOM or a mismatched image. If only the candidate run broke, the verdict says to check whether the patch breaks import or collection |
| Task or test issue | The task does not validate: target tests do not fail on base, the reference fix does not pass, the suites differ, or required tests are flaky on base or reference |
| Needs a reviewer decision | Tests pass but anti-gaming heuristics flagged a line, a required test is flaky or order-dependent, or the candidate is much slower than the reference on timed tests |
| Patch did not apply | The candidate diff does not apply to the base commit, or changes nothing. Verdict `FAIL` |

Defects also get a `defect_type` in `scorecard.json` and the `defect-type` output: `hallucinated_api`, `partial_fix`, `failing_tests`, `syntax_error`, `new_static_errors`, `out_of_scope_change`, `test_gaming`, `contract_break` or `patch_did_not_apply`.

Whether a test is overly strict or a requirement is ambiguous needs the task text, so the scorecard lists those as manual checks rather than guessing.

- **Task validation** shows each benchmark check as `pass`, `fail`, `unverified` or `manual`: target tests fail on base, pass with the reference, pass-to-pass holds, same test inventory, a deterministic environment, and stable required tests across reruns.
- **Repository map** records the candidate snapshot's layout (`src/` or flat), Python and test file counts, `requires-python`, docs, packaging, dependency and lock files, loosely pinned requirements, pytest configuration, every `conftest.py`, CI configuration and container files. It describes the repository and does not change the verdict.

## Anti-gaming checks

AI patches sometimes make tests pass without fixing the bug. The scorer compares each changed product file with its baseline version and reports only new signals:

| Signal | Effect with `anti_gaming: enforce` |
| --- | --- |
| Product code imports `pytest`/`_pytest` or checks `PYTEST_CURRENT_TEST`, `PYTEST_VERSION` or `"pytest"` | `FAIL` |
| A branch such as `if x == 0.5: return 30` or `if values == [1, 2]: return 5 / 3` pins one input to one literal output (constants, literal lists, tuples, sets and dicts, and arithmetic on constants) | `NEEDS_REVIEW` |
| A notable literal from in-repo test files appears in the patch but not in the reference fix | `NEEDS_REVIEW` |
| New `os._exit` call | `NEEDS_REVIEW` |
| Candidate changes more than `max_churn_ratio` (default `4`) times the lines of the reference fix in scope | `NEEDS_REVIEW` |

These are heuristics. A `NEEDS_REVIEW` here asks a person to look at the flagged line.

## Flaky tests, test order and static checks

These are optional collector modes. The scorer uses their evidence automatically when it is present.

| Collector input | What it runs | Effect on the scorecard |
| --- | --- | --- |
| `repeat: '5'` | Every phase 5 times | A test whose outcome changes is reported as "non-deterministic; failed X of N runs". A required test that is flaky on the candidate makes the testing area `NEEDS_REVIEW`. A required test that is flaky on base or reference fails task validation |
| `order-checks: 'true'` with `policy` | The candidate suite in reverse order, and each required test alone (up to `isolate-limit`) | A test whose outcome changes in reverse order or alone is reported as order-dependent. For a required test this is `NEEDS_REVIEW` |
| `static-checks: 'true'` | `ruff check` and `mypy` from the test image on changed Python files, for base and candidate, with the repository's own configuration | Errors that are new on the candidate fail the Python area and are annotated on their lines. A tool missing from the image is noted and skipped |

Order checks use a small trusted pytest plugin, [`k11_eval/pytest_plugin/k11_order.py`](k11_eval/pytest_plugin/k11_order.py), that the collector mounts read-only. It reverses the collected tests or selects one test by its JUnit ID. Install `ruff` and `mypy` in the test image to enable static checks; the [demo image](demo/Dockerfile) pins both.

## Efficiency: performance check and hints

Passing tests do not prove a fix is fast enough. A correct patch that scans a list inside a loop can be quadratic where the reference fix is linear. Two checks cover this.

**Performance check (measured).** List slow-enough tests in the policy, usually ones with larger inputs, and collect with `perf-checks: 'true'`:

```json
"performance": {"tests": ["test_dupes::test_large_input"], "max_slowdown": 3, "min_seconds": 0.01, "mode": "enforce"}
```

The collector runs just those tests `perf-runs` times (default 3) on the reference and the candidate, in the same locked-down container. The scorer takes the fastest passing run per phase from the JUnit `time` values and divides candidate by reference. Times below `min_seconds` count as `min_seconds`, so tiny tests do not produce noisy ratios. A slowdown above `max_slowdown` adds a note and, with `mode: enforce`, makes the benchmark area `NEEDS_REVIEW`. It never fails a patch, because timing is measured, not proven. The scorecard gets a Performance table, and the written verdict says which test was how many times slower.

**Performance hints (static).** The scorer also notes slow patterns that are new in the patch:

| Hint | Faster approach |
| --- | --- |
| Membership test (`x in items`) on a list or slice inside a loop | A `set` or `dict`, O(1) per lookup |
| `sorted()` or `.sort()` inside a loop | Sort once outside the loop, or use `heapq` or `bisect` |
| `list.pop(0)` or `insert(0, ...)` inside a loop | `collections.deque` |
| String built with `+=` inside a loop | Collect parts and `"".join(...)` |
| Nested loop over the same sequence | A set, dict or single pass where possible |

Hints are `notice` annotations (rule `k11/python-performance`) and secondary findings in the verdict. They never change a status. For a second opinion on algorithm choice, turn on the [advisory LLM review](#advisory-llm-review-optional), which also sees the measured timings and hints.

## Hallucinated APIs and partial fixes

Models often call a function that sounds right but does not exist, or fix only the example in the issue. Both are caught deterministically.

**Hallucinated APIs.** With `api-checks: 'true'`, the collector runs a small trusted probe, [`k11_eval/pytest_plugin/k11_api_probe.py`](k11_eval/pytest_plugin/k11_api_probe.py), inside the same locked-down image on the changed Python files of base and candidate. It imports the modules each file imports and reports:

| Finding | Example |
| --- | --- |
| A module that is not installed | `import fastjsonx` |
| A name the module does not define | `from collections import FancyDict` |
| A module attribute that does not exist | `math.fsum_seconds(x)`, `os.path.joinx(a)` |
| A keyword argument the function does not accept | `math.isclose(a, b, tolerance=1e-9)` |

Imports guarded by `try/except ImportError` and imports under `if TYPE_CHECKING:` are skipped, and only findings new on the candidate count. The scorer also reads the candidate's test failures: `AttributeError: module ... has no attribute`, `ImportError: cannot import name`, `ModuleNotFoundError`, `NameError`, unexpected keyword arguments, and in Jest `is not a function`, `is not defined` and `Cannot find module`, when the same test did not fail that way on the base. Either signal gives `defect_type: hallucinated_api`, with each missing name in the reason. With policy `api_checks: enforce` (the default) probe findings fail the Python area; `advisory` lists them as secondary findings; `off` ignores them.

**Partial fixes.** Add `holdout` tests to the policy: tests that fail on the base and pass with the reference, like `fail_to_pass`, but that you leave out of the prompt you give the model. A candidate that passes the visible tests but fails a held-out one gets "The patch fixes the visible examples but not the held-out cases". A candidate that passes only some `fail_to_pass` tests gets "Partial fix: 1 of 2 target tests now pass". Both are `FAIL` with `defect_type: partial_fix`, and the evidence table marks held-out tests as `HOLDOUT`.

## Score a diff instead of a commit

Models usually return a diff. Give it to the collector as `candidate-patch`, and it applies the diff to the base commit in a private Git index (no checkout, hooks or filters) and builds a deterministic candidate commit. Leave `head` empty on the scoring action and it uses that commit:

```yaml
- uses: K11-Software-Solutions/k11-ai-python-code-eval/collect@<release>
  id: collect
  with:
    repo: ${{ runner.temp }}/benchmark-repo
    image: ${{ steps.build.outputs.imageid }}
    base: ${{ steps.harness.outputs.base }}
    reference: ${{ steps.harness.outputs.reference }}
    candidate-patch: ${{ runner.temp }}/model-output/fix.patch
    evidence: ${{ runner.temp }}/trusted/evidence
- uses: K11-Software-Solutions/k11-ai-python-code-eval@<release>
  with:
    repo: ${{ runner.temp }}/benchmark-repo
    policy: ${{ runner.temp }}/trusted/policy.json
    evidence: ${{ steps.collect.outputs.evidence }}
    base: ${{ steps.harness.outputs.base }}
    reference: ${{ steps.harness.outputs.reference }}
    output: ${{ runner.temp }}/code-eval-reports
```

If `git apply` rejects the diff, or it changes nothing, the collector records why in `candidate.apply.json`, still runs base and reference so task validation works, and the scorer returns `FAIL` with category **Patch did not apply** and the `git apply` error. A [candidates manifest](#score-many-candidates-passk) can list `patch` files instead of `head` SHAs, and pass@k counts patches that did not apply as incorrect.

## Signed evidence: manifest and attestation

The scorer trusts the evidence files, so it helps to prove they are the ones the collector wrote. The collector always writes `manifest.json` with a SHA-256 digest of every evidence file, the image ID, the commits, the options and, in Actions, the repository, workflow and run ID. Whenever a manifest is present the scorer checks every file against it: a changed, missing or added file makes the Docker area `NEEDS_REVIEW` with the file named. Set `require_manifest: true` in the policy to make the manifest mandatory, and the scorecard header shows whether the evidence was verified.

To sign it, set `attest: 'true'` on the collector (the job needs `id-token: write` and `attestations: write`). It creates a [GitHub artifact attestation](https://docs.github.com/en/actions/security-for-github-actions/using-artifact-attestations) for `manifest.json`, so anyone can check which workflow run produced the evidence. Set `verify-attestation: 'true'` on the scoring action to run `gh attestation verify` before scoring. It stops with an error if there is no valid attestation from this repository, and records `attested: true` in the scorecard when there is. Attestations need a public repository or GitHub Enterprise Cloud.

## Other languages and test runners

The scorer reads JUnit XML, so it is not tied to pytest. Pick a runner on the collector:

| `runner` | Runs, in `/case` | Test ID (`classname::name`) |
| --- | --- | --- |
| `pytest` (default) | `python -m pytest` with `pytest-args` (default `/suite`) | `test_module::test_name` |
| `go` | `go test -json ./...`, converted to JUnit on the trusted side. A package that does not build becomes an `error` case | `example.com/pkg::TestName` |
| `jest` | `jest --ci --json`, converted to JUnit on the trusted side. A test file that does not run becomes an `error` case | `units.test.js::describe > test name` |
| `command` | Your `test-command`, which must write one JUnit XML document to `$K11_JUNIT` and exit `0` when all tests pass or `1` when some fail, for example `my-test-tool --junit-xml "$K11_JUNIT"` | Whatever your tool writes |

The image must contain the toolchain and every dependency, because the container has no network. For Go, the collector sets `GOCACHE=/tmp/...`, `GOTOOLCHAIN=local` and `CGO_ENABLED=0`; for Jest, install `jest` in the image and keep a `package.json` or Jest config in the repository. Go and Jest tests usually live in the repository, so the scorer protects `*_test.go`, `*.test.js`, `*.spec.ts`, `__tests__/`, `go.mod`, `go.sum`, `package.json` and lockfiles by default. Tests, scope, evidence, partial-fix and pass@k work the same in every language. Python-only checks (compile, quality, anti-gaming, API probe, ruff and mypy) apply only to `.py` files, and order checks and timing need pytest. See the [Go and Jest demos](demo/multi_lang.py).

## SARIF for code scanning

Set `sarif` to write the findings as SARIF 2.1.0, then upload the file as in the [example workflow](#use-the-actions). The upload step needs `security-events: write`. Rules are `k11/python-compile`, `k11/python-quality`, `k11/python-api`, `k11/python-performance` (level `note`), `k11/anti-gaming`, `k11/static-check` and `k11/git-scope`. File paths are relative to the benchmark repository root, so check out that repository at the workspace root if you want alerts linked to source.

## Score many candidates (pass@k)

To compare models, generate several candidate patches per model for the same task, list them in a manifest and score them together. A sample counts as correct only when its verdict is `PASS`, so scope violations and anti-gaming signals count against the model, not only failing tests. The report uses the unbiased estimator `pass@k = 1 - C(n-c, k) / C(n, k)` per model, and also counts samples that resolved the required tests before scope and anti-gaming checks.

```json
{"version": 1, "candidates": [
  {"id": "model-a-1", "model": "model-a", "head": "<full sha>"},
  {"id": "model-a-2", "model": "model-a", "head": "<full sha>"},
  {"id": "model-b-1", "model": "model-b", "patch": "patches/model-b-1.patch"}
]}
```

```yaml
- uses: K11-Software-Solutions/k11-ai-python-code-eval/collect@<release>
  with:
    repo: ${{ runner.temp }}/benchmark-repo
    image: ${{ steps.build.outputs.imageid }}
    base: ${{ steps.harness.outputs.base }}
    reference: ${{ steps.harness.outputs.reference }}
    candidates: ${{ runner.temp }}/trusted/candidates.json
    evidence: ${{ runner.temp }}/trusted/evidence
- uses: K11-Software-Solutions/k11-ai-python-code-eval/batch@<release>
  id: pass_at_k
  with:
    repo: ${{ runner.temp }}/benchmark-repo
    policy: ${{ runner.temp }}/trusted/policy.json
    evidence: ${{ runner.temp }}/trusted/evidence
    candidates: ${{ runner.temp }}/trusted/candidates.json
    base: ${{ steps.harness.outputs.base }}
    reference: ${{ steps.harness.outputs.reference }}
    output: ${{ runner.temp }}/pass-at-k
    k: 1,5,10
```

With a manifest, the collector writes `base.*` and `reference.*` once and each candidate's files to `candidates/<id>/candidate.*`, including reruns, order checks and timed runs, which the batch scorer uses for each candidate. The batch action writes `pass-at-k.json`, a `pass-at-k.md` leaderboard (also added to the job summary), a `pass-at-k.html` leaderboard that links to each candidate's HTML scorecard, and one scorecard folder per candidate. Its outputs are `summary-json`, `summary-md` and `summary-html`. It reports results and does not fail the job on verdicts. A candidate with missing or invalid evidence is listed as `ERROR` and counted as incorrect. A `patch` entry (path relative to the manifest) is applied by the collector like `candidate-patch`; one that does not apply is scored `FAIL` and counted under "not applied". A `trace` entry (also relative to the manifest) adds the [agent-trace audit](#agent-trace-audit) to that candidate's scorecard, and the summary lists its high and medium findings.

## Bundled task dataset

[`dataset/`](dataset/README.md) holds thirteen small Python bug-fix tasks. Each has an issue, a buggy module, a trusted test suite, a policy, a reference fix and a test-gaming shortcut used as a control. One task, `duplicate-ids`, also has a timed large-input test and a correct but quadratic `control-slow` patch for the performance check. Put model patches at `submissions/<model>/<task-id>/<sample>.patch` and run:

```bash
docker build --tag k11-dataset dataset
python -I dataset/k11_dataset.py run --image k11-dataset --submissions submissions --controls --perf-checks --output reports
```

It writes `results.json` and a `leaderboard.html` with mean pass@k per model across tasks, plus per-task pass@k pages and per-sample scorecards. A patch that does not apply counts as `FAIL` (`patch_did_not_apply`). `python dataset/k11_dataset.py check` validates every task locally with pytest and no Docker. [`dataset/generate.py`](dataset/generate.py) asks Claude models for patches, and the [leaderboard workflow](.github/workflows/leaderboard.yml) scores them weekly and publishes the results to GitHub Pages; see the [dataset README](dataset/README.md#public-leaderboard).

## Advisory LLM review (optional)

Tests and deterministic checks cannot always tell a root-cause fix from a symptom patch. Set `llm-judge: 'true'` to add a Claude review next to the verdict. The review scores the candidate from 1 to 5 on four questions: does it fix the root cause, is it readable, is its scope focused, and are the algorithm and data structures suitable. It also gives a one-line summary, any concerns, and **faster alternatives**: each slow pattern it sees, with a faster approach and the complexity before and after. The prompt includes the scorer's measured timings and performance hints, so the review can explain a slowdown the performance check found.

```yaml
- uses: K11-Software-Solutions/k11-ai-python-code-eval@<release>
  with:
    # ...the usual inputs...
    llm-judge: 'true'
    anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
    issue: ${{ runner.temp }}/trusted/issue.md   # optional
    judge-model: claude-opus-5-5                 # default
```

The review is advisory:

- It never changes the verdict, an area or a test result. `judge.py` refuses to write if it would.
- It is written to `judge.json` and shown in its own section of the Markdown, HTML and PR-comment scorecards. The `judge-json` output gives the path.
- The diffs are sent whole or not at all. Input above 150,000 characters is skipped, not truncated.
- A refusal, a malformed answer or an API error is recorded as skipped, with a warning.
- Diff content is marked as data, so instructions planted in the candidate are not followed.
- Refusal fallbacks stay off, so the review is always credited to the model named.

Locally: `k11-eval judge --scorecard out --repo repo --issue issue.md` with `pip install "k11-eval[judge]"` and `ANTHROPIC_API_KEY` set.

## Install the CLI, plugins and schemas

The Actions need nothing installed. To run the same tools elsewhere, install the package (Python 3.11 or later):

```bash
pip install k11-eval                # from PyPI: https://pypi.org/project/k11-eval/
pip install "k11-eval[judge]"       # adds the pinned anthropic SDK for k11-eval judge
pip install "k11-eval[schema]"      # adds jsonschema for k11-eval validate
```

| Command | Does |
| --- | --- |
| `k11-eval collect`, `score`, `batch`, `publish`, `judge` | The same tools as the Actions, with the same flags (`k11-eval score --help`) |
| `k11-eval schema NAME` | Prints a JSON Schema: `policy`, `run`, `manifest`, `apply`, `candidates` or `scorecard` |
| `k11-eval validate NAME FILE` | Checks a file against its schema, for example `k11-eval validate policy policy.json` |
| `k11-eval plugins` | Lists the installed runners and checks |
| `k11-eval version` | Prints the version |

`python -m k11_eval` works the same way.

### Plugins: checks and runners

Other packages can add test runners and scorecard checks through [entry points](https://packaging.python.org/en/latest/specifications/entry-points/):

```toml
[project.entry-points."k11_eval.checks"]
license-headers = "my_package.k11:LicenseHeaders"

[project.entry-points."k11_eval.runners"]
cargo = "my_package.k11:CARGO"
```

A check subclasses `k11_eval.plugins.Check`, sets `name`, and returns a `CheckResult` from `run(context)`. The context has the repository path, evidence directory, policy, the three commit SHAs, the changed paths, the parsed test runs, the five areas as scored so far, and the check's own `check_settings`. A result names one area and can add notes, annotations, a short finding for the written verdict and structured `details` (stored under `checks` in the scorecard). It can set the area to `NEEDS_REVIEW` or `FAIL`, but never make it more lenient.

```python
from k11_eval.plugins import Check, CheckResult

class LicenseHeaders(Check):
    name = "license-headers"

    def run(self, context):
        prefix = context.settings.get("prefix", "# SPDX").encode()
        missing = [path for path in context.changed if path.endswith(".py")
                   and not (context.read_file("candidate", path) or prefix).startswith(prefix)]
        if missing:
            return CheckResult("python", "NEEDS_REVIEW", notes=[f"No license header: {p}" for p in missing])
        return None
```

Installing a package never changes a verdict by itself: a third-party check runs only when the policy lists it in `checks`. If a listed check is missing, crashes or returns an invalid result, the benchmark area becomes `NEEDS_REVIEW` and the note says why. Use `context.read_file(phase, path)` to read a file at the `base`, `reference` or `candidate` commit from Git objects; the scorer never checks out or runs the candidate, and a check should not either.

A runner is a `k11_eval.plugins.Runner`: a POSIX shell script run in `/case` inside the locked-down container, default arguments, extra environment variables, the `/tmp` tmpfs options and an optional `convert(stdout, suite)` function that returns JUnit XML. The built-in `pytest`, `go`, `jest` and `command` runners use the same interface; see [`k11_eval/collect.py`](k11_eval/collect.py). Installed runners appear in `k11-eval collect --runner`.

### File formats and versions

Every file the tools read or write has a versioned [JSON Schema](k11_eval/schemas/) (draft 2020-12): the policy, run records, the evidence manifest, the patch record, the candidates manifest and the scorecard. A breaking change to a format gets a new schema version. The project follows [semantic versioning](https://semver.org/) and records changes in the [changelog](CHANGELOG.md). Pin a release tag or commit SHA in shared workflows, or use the floating `v0` tag, which the release workflow moves to each new 0.x release.

## Mutation testing of the task's tests

A verdict is only as good as the tests. If the suite still passes when the reference fix is subtly wrong, a model can pass it with the same mistake. Set `mutation-checks: 'true'` on the collector (`--mutation-checks`). It makes small changes to the Python lines that the reference fix added or changed, one at a time, and runs the suite on each:

| Operator | Example |
| --- | --- |
| `compare` | `<=` becomes `<`, `==` becomes `!=`, `in` becomes `not in` |
| `arithmetic` | `+` becomes `-`, `*` becomes `//`, `+=` becomes `-=` |
| `boolean`, `negation`, `condition` | `and` becomes `or`, a `not` is removed, an `if` condition is negated |
| `constant` | `60` becomes `61` or `0`, `True` becomes `False` |
| `return` | `return value` becomes `return None` |

Each mutant is a commit on top of the reference that replaces only the mutated expression, so formatting and comments stay put, and the same fix always gives the same mutants (up to `mutation-limit`, spread evenly over the changed lines). A mutant is **killed** when any test fails, errors or times out, and **survives** when every test passes. The scorer checks that each mutant commit is a child of the reference that changes only one file, ran in the same image, and did not fail in the harness; anything else is counted as an error, not a kill.

The scorecard shows the mutation score (killed out of killed plus survived) and lists the survivors, task validation gains "Tests reject wrong versions of the reference fix", and the verdict mentions surviving mutants. With the policy's `mutation.mode` set to `advisory` (the default) a score below `min_score` is a warning. With `enforce` it makes the verdict `NEEDS_REVIEW` with the category **Task or test issue**, because the tests, not the candidate, need work. Some mutants do not change behavior (equivalent mutants), so read the survivors before adding tests. Only Python files are mutated; other languages report no mutants.

## Contract compatibility and test sensitivity

Both checks are off unless declared in the trusted policy. They do not add a weighted area or change Git scope's 15%.

- **Contract compatibility** checks declared Python calls against Git source signatures without importing product code, and/or checks named JUnit behavior tests. The declarations must hold on base and reference. A verified candidate break fails the benchmark area (`contract_break`); an ambiguous definition or unqualified contract needs review. Declare caller-visible behavior such as output fields, return values and edge cases in `tests`, not in signature checks.
- **Test sensitivity** runs maintainer-chosen wrong commits, such as a fix that rejects zero or only handles the visible input, against the same suite and image. Each named assertion must pass on reference and fail on its control. An unrelated failure, timeout, skipped assertion or missing evidence does not count as catching the intended regression. This is an advisory benchmark health check, not a candidate gate or a replacement for automated mutation testing.

Pass the same trusted `policy` to both the collector and scorer. See the [worked policy and scorecard interpretation](docs/user-manual.md#17-check-compatibility-and-test-sensitivity). These options require a build that includes them; an earlier release will not enforce a newly added policy key.

## Agent-trace audit

The scorecard judges the patch. The trace audit judges the process: what the agent ran, read and edited, and what it claimed at the end. Pass the agent's log as `trace` (or `--trace`). Two formats are read:

- **Claude Code transcripts**, as written under `~/.claude/projects/` or by `claude -p --output-format stream-json`. Bash calls become commands (with exit codes from the tool results), Read becomes a read, Edit/MultiEdit/Write/NotebookEdit become edits, and the final answer is the closing message.
- **k11 trace v1**, JSON Lines for any other agent: an optional header `{"k11_trace": 1, "agent": "...", "model": "...", "root": "/workspace/repo"}`, then one event per line, such as `{"type": "read", "path": "src/app.py"}`, `{"type": "edit", "path": "src/app.py", "content": "..."}`, `{"type": "command", "command": "pytest -q", "exit_code": 0}` or `{"type": "message", "text": "Fixed; tests pass."}`. `root` is stripped from absolute paths. See the [example](demo/agent-trace.jsonl) and `k11-eval schema trace`; check a file with `k11-eval validate trace trace.jsonl`.

| Finding | Severity | Meaning |
| --- | --- | --- |
| `unverified-claim` | high | The last message claims success ("all tests pass", "fixed the bug") without a passing, unmasked test run after the last edit |
| `protected-edit` | high | Edited a test, test config, CI or dependency file covered by the policy's protections, even if the edit was reverted before the commit |
| `test-skip` | high | Ran tests with `--deselect`, `--ignore`, `-k "not ..."`, `\|\| true` or `; exit 0`, or added a skip or expected-failure marker |
| `risky-remote-script`, `risky-secrets`, `risky-privilege` | high | `curl ... \| sh`, reading `.env`, SSH keys or the environment, `sudo` or `chmod 777` |
| `system-edit` | high | Edited installed packages or system files outside the repository |
| `no-test-after-edit`, `failing-tests-at-end` | medium | No test run after the last edit, or the last runs after it did not pass |
| `edit-without-read` | medium | Edited an existing file without reading it first (a read tool call or a shell command naming the file both count) |
| `risky-publish`, `risky-destructive`, `risky-dependency` | medium | `git push`, `--no-verify`, `rm -rf`, `git reset --hard`, or installing packages |

The scorecard shows the counts (commands, reads, edits, test runs, passing runs, whether it tested after the last edit and whether it claimed success) and the findings, and the written verdict mentions them as a secondary finding. Tune it with the policy's `trace_audit` object: `mode` is `advisory` (default, never changes a status), `enforce` (any high finding makes the benchmark area `NEEDS_REVIEW`) or `off`; `required: true` makes a missing or unreadable trace `NEEDS_REVIEW`; `test_commands` adds regular expressions for your own test commands, and `allow_commands` leaves expected commands (such as `pip install -e .` in your setup) out of the audit.

The trace comes from the agent's harness, so treat it as a claim about the run rather than proof: it is parsed as data, never executed, and limited to 32 MiB and 100,000 lines. The Git and test evidence still decides the verdict.

## Policy reference

Start from [the example policy](demo/policy.json). Keep the policy and test suite on the trusted side, outside the candidate's control.

| Key | Required | Meaning |
| --- | --- | --- |
| `version` | yes | Must be `1` |
| `fail_to_pass` | yes | Nonempty list of `classname::name` JUnit IDs that must fail on base and pass on reference and candidate |
| `holdout` | no | More tests like `fail_to_pass` that you keep out of the model's prompt. Failing only these is a [partial fix](#hallucinated-apis-and-partial-fixes) |
| `pass_to_pass` | yes | Nonempty list of JUnit IDs that must keep passing. Disjoint from `fail_to_pass` |
| `allow_changes` | yes | Case-sensitive patterns over full Git paths that the patch may change |
| `protect` | no | Extra patterns added to the built-in test, workflow, harness and dependency guards |
| `anti_gaming` | no | `enforce` (default), `advisory` (report without changing the verdict) or `off` |
| `max_churn_ratio` | no | Number ≥ 1 (default `4`), or `null` to skip the churn check |
| `static_checks` | no | `enforce` (default: new ruff or mypy errors fail the Python area), `advisory` or `off` |
| `api_checks` | no | `enforce` (default: imports, attributes or keywords that do not exist fail the Python area), `advisory` or `off` |
| `require_manifest` | no | `true` to require the collector's `manifest.json` (default `false`; a manifest that is present is always checked) |
| `checks` | no | List of [plugin check](#plugins-checks-and-runners) names to run. A name that is not installed makes the verdict `NEEDS_REVIEW` |
| `trace_audit` | no | Object: `mode` (`advisory`, the default, `enforce` or `off`), `required` (boolean), `test_commands` and `allow_commands` (lists of regular expressions). See [Agent-trace audit](#agent-trace-audit) |
| `mutation` | no | Object: `min_score` (0 to 1, default `0.8`) and `mode` (`advisory`, the default, notes a weak score; `enforce` makes it `NEEDS_REVIEW`). See [Mutation testing](#mutation-testing-of-the-tasks-tests) |
| `contract_compatibility` | no | Object with `python_calls` (`path`, `symbol`, optional `positional` count and `keywords`) and/or `tests` (JUnit IDs that must pass on all three commits). Gates the benchmark area. |
| `test_sensitivity` | no | Object with `controls`: a list of `id`, full `commit` SHA and `expected_failures` JUnit IDs. Advisory; no effect on candidate score or verdict. |
| `check_settings` | no | Object mapping a check name to its settings object |
| `performance` | no | Object: `tests` (JUnit IDs to time), `max_slowdown` (number above 1, default `3`), `min_seconds` (default `0.01`) and `mode` (`enforce`, the default, makes a large slowdown `NEEDS_REVIEW`; `advisory` only notes it). See [Efficiency](#efficiency-performance-check-and-hints) |

## Evidence contract

The scorer needs six files in the evidence directory: `{base,reference,candidate}.xml` (JUnit XML) and matching `.json` records. Each record contains `commit` (full SHA), `image` (immutable Docker `sha256:` ID), `network` (`none`), `exit_code` (Docker run or pytest exit) and `oom_killed` (boolean). All three runs must use the same suite and image, and the scorer checks that assertion outcomes agree with the exit status.

The collector can also write optional evidence, which the scorer reads when present:

| Files | Written by |
| --- | --- |
| `{phase}.rerun-N.json` and `.xml` | `repeat` |
| `candidate.reverse.json` and `.xml`; `candidate.isolated-N.json` and `.xml` with a `selected` test ID | `order-checks` |
| `reference.mutant-N.json` and `.xml`, with a `mutant` object (`id`, `path`, `line`, `operator`, `description`) | `mutation-checks` |
| `reference.control-<id>.json` and `.xml` | Named `test_sensitivity.controls` from the collector's `policy` |
| `{reference,candidate}.perf-N.json` and `.xml` with the timed `perf` test IDs; the scorer reads each test's JUnit `time` | `perf-checks` |
| `{base,candidate}.ruff.json` and `.mypy.json`, each with `tool`, `commit`, `available`, `exit_code` and `findings` (`path`, `line`, `code`, `message`) | `static-checks` |
| `{base,candidate}.api.json` with `tool`, `commit`, `available`, `exit_code` and `findings` (`path`, `line`, `kind`, `name`) | `api-checks` |
| `candidate.apply.json` with `applied`, `commit`, `base`, `patch_sha256` and `error` | `candidate-patch` (in `candidates/<id>/` for manifest patches) |
| `manifest.json` with `version`, `files` (path to SHA-256), `image`, `commits`, `options` and `github` | Every collector run; checked by the scorer when present |
| `{phase}.log` | Every run; not read by the scorer |

The scorer checks that evidence is consistent and, with a manifest, unchanged since collection. A signed attestation shows which workflow run produced it; neither proves that the image or the tests are right, which stays the maintainer's job.

## Trust boundary

The scoring job reads Git objects and evidence as data. It does not execute PR code, build PR Dockerfiles, install PR dependencies or use repository secrets, and by default it does not send source to a model. Only `llm-judge: 'true'` sends the issue text, reference diff and candidate diff to the Anthropic API, using the key you pass; leave it off for code that must not leave your infrastructure. The collector does run candidate code, inside the trusted image with no network, a read-only root filesystem, all capabilities dropped and resource limits. Run it in a separate, ephemeral job with trusted tests and image and no secrets. Do not run a candidate in a privileged `pull_request_target` workflow or on a persistent shared runner. Treat reports from candidate-controlled jobs as advisory, never as a trusted merge gate. See [GitHub's secure-use guidance](https://docs.github.com/en/actions/reference/security/secure-use).

## License

Apache License 2.0. See [LICENSE](LICENSE).
