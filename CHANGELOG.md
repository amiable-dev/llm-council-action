# Changelog

## 2.0.1

### Fixed
- **`skip-draft` no longer trusts the triggering event alone.** A push followed within seconds by "ready for review" can leave only the push's run, whose event still says draft. The action then reported `not_applicable` (`draft`) and a green step on a pull request that was ready. It now asks GitHub whether the pull request is a draft at that moment and skips only on a yes. If it is no longer a draft, or GitHub does not answer, the pull request is reviewed.

### Added
- `github-token` input (default: the workflow token) for that question. It needs `pull-requests: read`. Without it, a draft is reviewed and a warning says why.

## 2.0.0

The action now reports what the council decided by reading the gate's JSON result, and a review that did not happen can no longer show green. Design: llm-council [ADR-057](https://github.com/amiable-dev/llm-council/blob/master/docs/adr/ADR-057-council-gate-required-ci-lane.md). Needs llm-council-core 1.2.0 or later.

See [Migrating from v1](README.md#migrating-from-v1). `@v1` keeps its behaviour.

### Changed (breaking)
- A review that did not run (`not_run`: no key, no credit, timeout, unreadable result) always fails the step. In v1 it was `UNCLEAR` and green by default.
- An `inconclusive` result fails the step by default. `unclear-policy: pass` makes it green.
- `verdict` is `pass`, `fail` or `unclear`, read from the result. `summary` is one line. `confidence` is read from the result.
- Structured findings are on by default.
- On a pull request, a `snapshot` that is not a merge commit is refused unless `base` is given.
- `command` values other than `gate` are refused. They never worked: the CLI has no such subcommands, and v1 reported the resulting error as a green `UNCLEAR`.

### Added
- Outputs: `outcome`, `outcome-reason`, `result-path`, `unclear-reason`, `verdict-source`, `findings-critical`, `findings-major`, `findings-minor`, `coverage-status`, `verification-id`, `reviewed-sha`, `head-sha`, `base-sha`, `core-version`, `schema-version`.
- Inputs: `tier`, `base`, `structured-findings`, `unclear-policy`, `upload-result`, `result-retention-days`, `paths`, `skip-draft`.
- `not_applicable` results for drafts (`skip-draft`) and for changes that match no `paths` glob, so the job can always run as a required check.
- A check that the result is about the pull request's head commit (`subject_mismatch`).
- A scheduled check that the default llm-council-core version is current.
- Tests and CI for the action itself.

### Deprecated
- `fail-on-unclear` (use `unclear-policy`) and `command`.

### Security
- Inputs reach the script through environment variables and are no longer interpolated into shell text.
- The gate's log output cannot issue workflow commands.
- Third-party actions are pinned to commits.
