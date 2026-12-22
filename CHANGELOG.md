# Changelog

All notable changes to K11 AI Python Code Eval. The project follows [Semantic Versioning](https://semver.org/):
while the version is 0.x, a minor release may change inputs or file formats, and the release notes say how.
The Action inputs and outputs, the policy keys and the JSON file formats (see `k11_eval/schemas/`) are the
public interface. The floating `v0` tag always points at the latest 0.x release.

## Unreleased

## 0.4.0 - 2026-12-21

### Added
- Everyday PR mode (`mode: pr` in both actions, `--mode pr` on the CLI) compares the base and candidate commits with the same trusted pytest suite. No reference fix or API key is required.
- PR scorecards flag new failures, lost passes and changes to the test inventory. An unchanged base failure or insufficient evidence gets `NEEDS_REVIEW`.

### Compatibility
- Benchmark mode stays the default and continues to require base, reference and candidate commits. Existing benchmark workflows do not need to change.

## 0.3.0 - 2026-12-21

### Added
- `contract_compatibility`: opt-in gate for declared Python call shapes and trusted JUnit behavior contracts.
  A confirmed break fails the benchmark area; an unverified contract needs review. Rubric weights are unchanged.
- `test_sensitivity`: advisory benchmark health check for maintainer-selected known-bad commits. The collector
  runs them in the same Docker image and suite, and the scorecard shows whether the named assertions caught them.
  A weak or unverified result does not change the candidate verdict.

## 0.2.0 - 2026-12-16

### Added
- Apache License 2.0 (`LICENSE`); the package metadata declares `Apache-2.0`.
- `k11_eval` Python package with a `k11-eval` command (`collect`, `score`, `batch`, `publish`, `judge`,
  `schema`, `validate`, `plugins`, `version`), installable with `pip install k11-eval` once published.
- Plugin interfaces: test runners and scorecard checks can come from other installed packages through the
  `k11_eval.runners` and `k11_eval.checks` entry points. Third-party checks run only when the policy names
  them in `checks`, get their settings from `check_settings`, and can only make an area stricter.
- Versioned JSON Schemas (draft 2020-12) for the policy, run records, evidence manifest, patch record,
  candidates manifest and scorecard.
- Release workflow: builds the wheel and sdist, attaches them to the GitHub release, publishes to PyPI by
  trusted publishing when enabled, and moves the floating major tag.

### Added (agent-trace audit)
- `trace` input, `--trace` flag and candidates-manifest `trace` field: audits the agent's log (Claude Code
  transcripts or k11 trace v1 JSON Lines) for unverified success claims, missing test runs after the last edit,
  edits without reads, protected-file edits, test skipping and risky commands. Policy `trace_audit` sets
  `advisory` (default), `enforce` or `off`, and `required`. New `trace` JSON Schema.

### Added (mutation testing)
- Collector `mutation-checks` and `mutation-limit` (`--mutation-checks`): runs the suite against deterministic AST
  mutants of the reference fix's changed Python lines, written as `reference.mutant-N` evidence.
- The scorer reports the mutation score, surviving mutants, a task-validation check and a secondary finding.
  Policy `mutation` sets `min_score` and `advisory` or `enforce` mode.
- `dataset/k11_dataset.py check --mutation` and `run --mutation`. Every bundled task's policy enforces a score of 0.8,
  and `inclusive-range` gained `test_lower_bound_is_inclusive` after a mutant survived.

### Changed
- The code moved from top-level scripts into `k11_eval/`. `score.py`, `collect.py`, `batch.py`, `publish.py`
  and `judge.py` remain as thin wrappers, so existing commands and Action inputs keep working.
- The pytest plugins moved from `pytest_plugin/` to `k11_eval/pytest_plugin/`.

### Fixed
- An f-string in the HTML scorecard reused its outer quote, which only Python 3.12 and later accept.

### Also added since 0.1.0 (pull requests #1 to #10)

- Evidence collector action (`collect/`) with locked-down Docker runs, flaky-test reruns (`repeat`),
  run-order checks, ruff and mypy static checks, timed performance runs and runtime API probes.
- Go, Jest and custom-command runners alongside pytest.
- Patch candidates (`candidate-patch`) and the `patch_did_not_apply` category.
- Hallucinated-API and partial-fix (holdout tests) detection; anti-gaming checks for hard-coded test values,
  special-cased constants and excess churn.
- GitHub outputs, annotations, a sticky PR comment and SARIF upload; an HTML scorecard and leaderboard.
- pass@k batch mode for many candidates and models.
- Evidence manifest with SHA-256 hashes and optional signed build-provenance attestation.
- A bundled 13-task dataset with control candidates and a scheduled GitHub Pages leaderboard.
- An optional advisory Claude review (`llm-judge`) that never changes the verdict.

## 0.1.0 - 2026-12-15

- First Marketplace release: scores base, reference and candidate commits from trusted Docker and pytest
  JUnit evidence and a `policy.json`, across five areas, with a PASS, FAIL or NEEDS_REVIEW verdict.
