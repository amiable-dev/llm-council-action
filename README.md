# LLM Council Action

A GitHub Action that asks an [LLM Council](https://github.com/amiable-dev/llm-council) to review a change and reports what it decided, as a check you can require.

[![GitHub Marketplace](https://img.shields.io/badge/Marketplace-LLM%20Council-green?logo=github)](https://github.com/marketplace/actions/llm-council-quality-gate)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

This is **v2**. It needs llm-council-core 1.2.0 or later. For v1, see [Migrating from v1](#migrating-from-v1).

## What it does

Several models review the change, review each other's answers without knowing who wrote them, and a chairman model writes the result. The action runs `llm-council gate`, reads its [JSON result](https://github.com/amiable-dev/llm-council/blob/master/docs/reference/gate-json.md), and sets the step's colour and outputs from that document.

The step is green in three cases only:

| `outcome` | Meaning | Step |
|---|---|---|
| `pass` | The council reviewed the change and passed it. | green |
| `fail` | The council reviewed the change and found a blocking problem. | red |
| `inconclusive` | The council reviewed, and the result does not stand as a pass. | red, or green with `unclear-policy: pass` |
| `not_run` | The review did not happen or did not complete: no API key, no credit, a timeout, an unreadable result. | **always red** |
| `not_applicable` | The council was not asked: a draft with `skip-draft`, or no changed path matches `paths`. | green |

No input makes a review that did not happen show green.

## Quick start

```yaml
name: Council gate
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]

permissions:
  contents: read

jobs:
  council-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0   # the gate compares the merge commit with its parent

      - uses: amiable-dev/llm-council-action@v2
        with:
          skip-draft: true
          paths: |
            src/**
            tests/**
        env:
          OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
```

Leave `snapshot` at its default on a pull request. The default is the merge commit GitHub checks out, and the gate reviews everything the pull request changes. If you pass the head commit instead, pass `base` as well; a head commit on its own would review only its last commit, and the action refuses that.

## Inputs

| Input | Description | Default |
|---|---|---|
| `snapshot` | Commit to review. | `${{ github.sha }}` |
| `base` | Commit the change is measured against (`gate --base`). The changed set becomes everything between the merge base and `snapshot`. | none |
| `tier` | `quick`, `balanced`, `high` or `reasoning`. | the llm-council default (`balanced`) |
| `file-paths` | Specific files to review, space-separated. | what the commit changed |
| `paths` | Globs, one per line. When no changed path matches, the council is not asked and the outcome is `not_applicable`. `*` stays in one directory, `**` crosses directories, `?` is one character, `!glob` excludes. Character classes (`[ab]`), braces and escapes are not supported and are refused. | none (always review) |
| `skip-draft` | `true`: a draft pull request is not reviewed and the outcome is `not_applicable`. The action first asks GitHub whether the pull request is still a draft; if it is not, or GitHub does not answer, it is reviewed. | `false` |
| `github-token` | Token for that question. Needs `pull-requests: read`. | `${{ github.token }}` |
| `structured-findings` | Ask for structured findings, so the verdict is computed from them and not read from prose. | `true` |
| `unclear-policy` | What `inconclusive` does to the step: `fail` or `pass`. | `fail` |
| `upload-result` | `true`: upload the result JSON as an artifact named `council-gate-<sha>` (the PR head when known, otherwise the reviewed commit). See the warning below. | `false` |
| `result-retention-days` | Retention for that artifact. | the repository default |
| `confidence-threshold` | Passed to the gate. It cannot change a verdict computed from structured findings. It applies only when `verdict-source` is `legacy`. | `0.8` |
| `rubric-focus` | `Security`, `Performance`, `Testing` or `General`. | `General` |
| `version` | llm-council-core version to install, or `latest`. | the version this release was tested with |
| `python-version` | Python version. | `3.11` |
| `fail-on-unclear` | Deprecated. `true` means `unclear-policy: fail`, `false` means `unclear-policy: pass`. `unclear-policy` wins when both are set. | none |
| `command` | Deprecated and ignored. | none |

**`upload-result` publishes the findings.** The result contains the council's findings and the chairman's reasoning, which can describe weaknesses in the code. Anyone who can read the repository can download its artifacts; for a public repository that is everyone.

## Outputs

Every output is read from the result JSON.

| Output | Description |
|---|---|
| `outcome` | `pass`, `fail`, `inconclusive`, `not_run` or `not_applicable`. **Read this one.** |
| `outcome-reason` | Why, for `inconclusive`, `not_run` and `not_applicable`. |
| `result-path` | Path of the result JSON on the runner. |
| `verdict` | The verify verdict: `pass`, `fail` or `unclear`. Empty when the council was not asked. |
| `unclear-reason` | The verify result's `unclear_reason`. |
| `verdict-source` | `mechanical` (computed from structured findings), `legacy` or `chairman_disabled`. |
| `findings-critical`, `findings-major`, `findings-minor` | Counts. **Empty, not `0`,** unless `verdict-source` is `mechanical`: unknown is not zero. |
| `coverage-status` | `complete`, `acknowledged`, `incomplete` or `unknown`. |
| `verification-id` | Id of the verification run. |
| `reviewed-sha`, `head-sha`, `base-sha` | The commit the council was given, the pull request head, and the commit the change was measured against. |
| `core-version`, `schema-version` | The llm-council-core version that ran and the result's `gate.schema_version`. |
| `confidence` | Telemetry. Do not gate on it. |
| `exit-code` | The gate's exit code: `0` pass, `1` fail, `2` inconclusive or not run, `3` nothing reviewable. Empty for `not_applicable`. |
| `summary` | One line: the outcome and its reason. |
| `transcript-path` | Path of the verification transcript on the runner, when there is one. |

### Reasons the action adds

The gate's own reasons are listed in the [gate JSON reference](https://github.com/amiable-dev/llm-council/blob/master/docs/reference/gate-json.md). The action adds these:

| `outcome` | `outcome-reason` | Meaning |
|---|---|---|
| `not_applicable` | `draft` | Draft pull request and `skip-draft: true`. |
| `not_applicable` | `no_matching_paths` | No changed path matches `paths`. |
| `not_run` | `subject_incomplete` | On a pull request, `snapshot` is not the pull request's merge commit and no `base` was given. |
| `not_run` | `event_unreadable` | A pull request run whose event payload has no readable head commit. |
| `not_run` | `subject_mismatch` | The result is about a different commit than the pull request head. |
| `not_run` | `changed_paths_unavailable` | `paths` is set and the changed files could not be listed. Check out with `fetch-depth: 0`. |
| `not_run` | `no_output`, `output_not_json`, `no_gate_object`, `unknown_schema_version`, `unknown_outcome` | The gate printed nothing the action can read. The usual cause is `version` below 1.2.0. |
| `not_run` | `invalid_input`, `unsupported_command` | An input the action will not pass on: a `snapshot`, `base` or `file-paths` entry that starts with `-`, unbalanced quotes in `file-paths`, unsupported glob syntax in `paths`, or a `command` other than `gate`. |

## Using it as a required check

A required check must report on every pull request, so do not put `paths:` on the workflow trigger or `if:` on the job: a job that does not run never reports, and the pull request waits forever. Use the `paths` and `skip-draft` inputs instead. The job then always runs, and ends green with `not_applicable` when there is nothing to review.

Three things to know first:

- **Fork pull requests fail.** GitHub gives them no secrets, so the council cannot run, and that is `not_run`. Do not switch to `pull_request_target`: it would give your API key to code from the fork.
- **Dependabot pull requests fail** unless the API key is also stored as a Dependabot secret.
- **A tool that decides on merging should read the result, not the colour.** Turn on `upload-result`, fetch the artifact from the workflow run for the pull request's current head commit, and accept it only when `gate.outcome` is `pass` (or a `not_applicable` you accept) and `gate.head_sha` and `gate.base_sha` are the commits you are about to merge.

## Examples

### Fail only on a real failure, tolerate an unsure council

```yaml
- uses: amiable-dev/llm-council-action@v2
  with:
    unclear-policy: pass
  env:
    OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
```

A review that did not run still fails.

### Review the head commit against a base

```yaml
- uses: amiable-dev/llm-council-action@v2
  with:
    snapshot: ${{ github.event.pull_request.head.sha }}
    base: ${{ github.event.pull_request.base.sha }}
  env:
    OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
```

### A higher tier and a security focus on chosen files

```yaml
- uses: amiable-dev/llm-council-action@v2
  with:
    tier: high
    rubric-focus: Security
    file-paths: src/auth.py src/api.py
  env:
    OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
```

### Use the outputs

```yaml
- uses: amiable-dev/llm-council-action@v2
  id: council
  continue-on-error: true
  env:
    OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}

- name: Report
  env:
    OUTCOME: ${{ steps.council.outputs.outcome }}
    REASON: ${{ steps.council.outputs.outcome-reason }}
    CRITICAL: ${{ steps.council.outputs.findings-critical }}
  run: echo "council: $OUTCOME ${REASON:+($REASON)} critical=${CRITICAL:-unknown}"
```

Pass outputs to scripts through `env`, as above, and not by writing `${{ }}` inside the script.

## API keys

Set the key as an environment variable on the step.

| Variable | Provider |
|---|---|
| `OPENROUTER_API_KEY` | OpenRouter (one key for many models) |
| `OPENAI_API_KEY` | OpenAI |
| `ANTHROPIC_API_KEY` | Anthropic |

Store it as a repository secret (**Settings → Secrets and variables → Actions**, or `gh secret set OPENROUTER_API_KEY`).

## Migrating from v1

v1 keeps working and keeps its behaviour. Pin `@v1` to stay on it. Moving to `@v2` changes these things:

| | v1 | v2 |
|---|---|---|
| A review that did not run (no key, no credit, timeout) | `UNCLEAR`, green by default | `not_run`, **always red** |
| An unsure council | `UNCLEAR`, green by default | `inconclusive`, **red by default**; `unclear-policy: pass` restores green |
| `verdict` output | `PASS`, `FAIL`, `UNCLEAR`, `ERROR`, derived from the exit code | `pass`, `fail`, `unclear`, read from the result; empty when the council was not asked |
| `confidence` output | found by searching the text output | read from the result; telemetry only |
| `summary` output | the full text output | one line; the detail is in the file at `result-path` |
| Structured findings | off unless you set the environment variable | on by default (`structured-findings: false` turns them off) |
| `fail-on-unclear` | `false` by default | deprecated alias of `unclear-policy`; covers `inconclusive` only |
| `command` | `gate`, `verify` or `review` | deprecated. Only `gate` ever existed in the CLI; any other value is now `not_run` and red, where v1 showed it as a green `UNCLEAR` |
| Pull request with a head commit as `snapshot` | reviewed the last commit only, reported as the pull request | refused (`subject_incomplete`) unless `base` is given |
| llm-council-core | any version | 1.2.0 or later |

What to do:

1. Change `@v1` to `@v2`, and make sure checkout uses `fetch-depth: 0`.
2. If a step reads `verdict`, switch it to `outcome` and compare with lower-case values.
3. If you relied on unclear results being green, decide between `unclear-policy: pass` (an unsure council is tolerated) and the default. A review that did not run fails either way.
4. Replace `fail-on-unclear` with `unclear-policy`.
5. Remove `command`.
6. If you pin `version`, raise it to 1.2.0 or later.

## Versions

The action has its own version, in [`VERSION`](VERSION). The `v2` tag moves to the latest v2 release. The default `version` input follows llm-council-core releases; a [scheduled check](.github/workflows/pin-check.yml) fails when it falls more than one minor release behind or the major differs.

For maintainers: the core repository's `sync-action.yml` updates the default `version` and moves the major tag named in `VERSION`. It needs a fine-grained token for this repository with **Contents: read and write**, stored as `ACTION_REPO_PAT` in the core repository.

## Related

- [llm-council](https://github.com/amiable-dev/llm-council), the core library and CLI
- [Gate JSON result](https://github.com/amiable-dev/llm-council/blob/master/docs/reference/gate-json.md)
- [ADR-057](https://github.com/amiable-dev/llm-council/blob/master/docs/adr/ADR-057-council-gate-required-ci-lane.md), the design behind v2

## License

MIT. See [LICENSE](LICENSE).
