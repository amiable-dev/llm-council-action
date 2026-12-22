"""llm-council-action v2: run `llm-council gate` and report its JSON result.

Standard library only. The rules this file keeps (llm-council ADR-057 D4):

- Every output is read from the gate's JSON document, never from its text.
- The step is green only on positive evidence: `pass`, `not_applicable`, or
  `inconclusive` when the caller chose `unclear-policy: pass`. Anything this
  file cannot read or does not know is `not_run`, and `not_run` is red.
- Inputs arrive through the environment, never by interpolation into a shell.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
OUTCOMES = ("pass", "fail", "inconclusive", "not_run", "not_applicable")
PR_EVENTS = ("pull_request", "pull_request_target")
_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")

GitRunner = Callable[[Sequence[str]], Optional[str]]
GateRunner = Callable[[List[str], Dict[str, str]], Tuple[int, str]]
# Is the pull request a draft right now? None when that cannot be confirmed.
DraftCheck = Callable[["Event"], Optional[bool]]


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------


@dataclass
class Inputs:
    snapshot: str = ""
    base: str = ""
    tier: str = ""
    file_paths: str = ""
    confidence_threshold: str = ""
    rubric_focus: str = ""
    structured_findings: str = "true"
    unclear_policy: str = ""
    fail_on_unclear: str = ""
    paths: str = ""
    skip_draft: str = "false"
    command: str = ""

    @classmethod
    def from_env(cls, env: Dict[str, str]) -> "Inputs":
        values = {}
        for name in cls.__dataclass_fields__:
            values[name] = env.get("INPUT_" + name.upper(), "").strip()
        if not values["structured_findings"]:
            values["structured_findings"] = "true"
        return cls(**values)


@dataclass
class Event:
    name: str = ""
    is_pr: bool = False
    draft: bool = False
    head_sha: Optional[str] = None
    base_sha: Optional[str] = None
    # A pull request event whose payload could not be read. The run is still
    # a pull request run; it is refused, not treated as something else.
    unreadable: bool = False
    number: Optional[int] = None
    repo: Optional[str] = None  # owner/name of the repository the PR targets

    @classmethod
    def load(cls, name: str, path: str) -> "Event":
        if name not in PR_EVENTS:
            return cls(name=name)
        payload: Dict[str, Any] = {}
        try:
            with open(path, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                payload = loaded
        except (OSError, ValueError):
            payload = {}
        pr = payload.get("pull_request")
        if not isinstance(pr, dict):
            return cls(name=name, is_pr=True, unreadable=True)
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
        number, repo = pr.get("number"), base_repo.get("full_name")
        return cls(
            number=number if isinstance(number, int) and not isinstance(number, bool) and number > 0 else None,
            repo=repo if isinstance(repo, str) and _REPO.match(repo) else None,
            name=name,
            is_pr=True,
            # Only a literal `true` is a draft. Unknown is "not a draft",
            # because a draft is a reason to skip the review.
            draft=pr.get("draft") is True,
            head_sha=_sha_or_none(head.get("sha")),
            base_sha=_sha_or_none(base.get("sha")),
            unreadable=_sha_or_none(head.get("sha")) is None,
        )


def _sha_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _SHA.match(value) else None


def resolve_unclear_policy(unclear_policy: str, fail_on_unclear: str) -> Tuple[str, List[str]]:
    """`fail` or `pass`, plus warnings. An unreadable value is `fail`."""
    warnings: List[str] = []
    alias: Optional[str] = None
    if fail_on_unclear:
        warnings.append(
            "`fail-on-unclear` is deprecated. Use `unclear-policy: fail` or `unclear-policy: pass`."
        )
        lowered = fail_on_unclear.lower()
        if lowered in _TRUE:
            alias = "fail"
        elif lowered in _FALSE:
            alias = "pass"
        else:
            alias = "fail"
            warnings.append(f"`fail-on-unclear: {fail_on_unclear}` is not true or false; treated as true.")
    if unclear_policy:
        lowered = unclear_policy.lower()
        if lowered in ("fail", "pass"):
            return lowered, warnings
        warnings.append(f"`unclear-policy: {unclear_policy}` is not `fail` or `pass`; treated as `fail`.")
        return "fail", warnings
    return alias or "fail", warnings


# --------------------------------------------------------------------------
# Path filter
# --------------------------------------------------------------------------


_UNSUPPORTED_GLOB = re.compile(r"[\[\]{}\\]")


def unsupported_globs(globs: Sequence[str]) -> List[str]:
    """Globs using syntax this filter does not implement (character classes,
    braces, escapes). They are refused: a pattern that silently matches
    nothing would skip a review."""
    return [g for g in globs if _UNSUPPORTED_GLOB.search(g) or g in ("!", "")]


def _glob_to_regex(glob: str) -> "re.Pattern[str]":
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out), re.DOTALL)


def parse_globs(text: str) -> List[str]:
    """One glob per line or separated by spaces; `#` starts a comment line."""
    globs: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            globs.extend(line.split())
    return globs


def any_path_matches(paths: Sequence[str], globs: Sequence[str]) -> bool:
    """GitHub `paths:` semantics: `*` stays in one directory, `**` crosses
    them, and a `!pattern` removes what earlier patterns matched."""
    compiled = [(g.startswith("!"), _glob_to_regex(g[1:] if g.startswith("!") else g)) for g in globs]
    for path in paths:
        matched = False
        for negated, regex in compiled:
            if regex.fullmatch(path):
                matched = not negated
        if matched:
            return True
    return False


# --------------------------------------------------------------------------
# Git
# --------------------------------------------------------------------------


def run_git(args: Sequence[str]) -> Optional[str]:
    """stdout of one git command, or None when it fails."""
    try:
        proc = subprocess.run(
            ["git", *args], capture_output=True, timeout=120, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def commit_and_parents(git: GitRunner, rev: str) -> Optional[List[str]]:
    """`[sha, parent, ...]` for `rev`, or None when it does not resolve."""
    if not rev or rev.startswith("-"):
        return None
    out = git(["rev-list", "--parents", "-n", "1", rev + "^{commit}", "--"])
    parts = (out or "").split()
    if not parts or not all(_SHA.match(p) for p in parts):
        return None
    return parts


def changed_paths(git: GitRunner, snapshot: str, base: str) -> Optional[List[str]]:
    """The paths the gate will treat as changed, or None when unknown.

    Mirrors the gate: with `base`, merge-base(base, snapshot)..snapshot;
    without it, the snapshot against its first parent.
    """
    if not snapshot or snapshot.startswith("-") or base.startswith("-"):
        return None
    if base:
        merge_base = (git(["merge-base", base, snapshot]) or "").strip()
        if not _SHA.match(merge_base):
            return None
        start = merge_base
    else:
        start = snapshot + "^1"
    out = git(["diff", "--name-only", "-z", "--no-renames", start, snapshot, "--"])
    if out is None:
        return None
    return [p for p in out.split("\0") if p]


# --------------------------------------------------------------------------
# Documents this action writes itself
# --------------------------------------------------------------------------


def authored_document(
    outcome: str,
    reason: str,
    *,
    reviewed_sha: Optional[str] = None,
    base_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
    core_version: Optional[str] = None,
    tier: Optional[str] = None,
    detail: str = "",
) -> Dict[str, Any]:
    """A document in the gate schema for a result the gate did not print.

    `not_applicable` carries no verify fields. `not_run` carries the two the
    schema requires for it (`verdict`, `exit_code`), with the values the gate
    itself uses when it stops before the council runs.
    """
    gate: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "core_version": core_version,
        "outcome": outcome,
        "outcome_reason": reason,
        "exit_code": None if outcome == "not_applicable" else 2,
        "reviewed_sha": reviewed_sha,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "ignore_source": None,
        "tier": tier or None,
        "coverage_status": "unknown",
    }
    doc: Dict[str, Any] = {"gate": gate, "written_by": "llm-council-action"}
    if outcome != "not_applicable":
        doc["verdict"] = "unclear"
        doc["exit_code"] = 2
    if detail:
        doc["rationale"] = detail
    return doc


def read_gate_output(text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """`(document, problem)`. The document is None when stdout is not a gate
    result this action understands; `problem` is the `not_run` reason."""
    if not text.strip():
        return None, "no_output"
    try:
        doc = json.loads(text)
    except ValueError:
        return None, "output_not_json"
    if not isinstance(doc, dict):
        return None, "output_not_json"
    gate = doc.get("gate")
    if not isinstance(gate, dict):
        return None, "no_gate_object"
    if gate.get("schema_version") != SCHEMA_VERSION:
        return None, "unknown_schema_version"
    if gate.get("outcome") not in ("pass", "fail", "inconclusive", "not_run"):
        return None, "unknown_outcome"
    return doc, ""


def mark_not_run(doc: Dict[str, Any], reason: str, detail: str) -> Dict[str, Any]:
    """Turn a gate document into `not_run`, keeping what the gate reported."""
    gate = dict(doc["gate"])
    out = dict(doc)
    # What the gate said, kept apart so no reader takes it for the result.
    out["gate_result_before_action"] = {
        "outcome": gate.get("outcome"),
        "outcome_reason": gate.get("outcome_reason"),
        "verdict": doc.get("verdict"),
        "exit_code": doc.get("exit_code"),
    }
    gate["outcome"] = "not_run"
    gate["outcome_reason"] = reason
    gate["exit_code"] = 2
    out["gate"] = gate
    out["verdict"] = "unclear"
    out["exit_code"] = 2
    out["action_note"] = detail
    return out


# --------------------------------------------------------------------------
# The decision
# --------------------------------------------------------------------------


@dataclass
class Result:
    document: Dict[str, Any]
    step_exit: int
    annotations: List[Tuple[str, str]] = field(default_factory=list)  # (level, message)


def decide_step(outcome: Any, unclear_policy: str) -> int:
    """0 only for `pass`, `not_applicable`, and a tolerated `inconclusive`."""
    if outcome in ("pass", "not_applicable"):
        return 0
    if outcome == "inconclusive" and unclear_policy == "pass":
        return 0
    return 1


def parse_file_paths(text: str) -> Optional[List[str]]:
    """The `file-paths` input as a list, or None when it cannot be used:
    unbalanced quotes, or an entry the gate would read as an option."""
    try:
        files = shlex.split(text)
    except ValueError:
        return None
    if any(f.startswith("-") for f in files):
        return None
    return files


def build_gate_argv(inputs: Inputs) -> List[str]:
    argv = ["llm-council", "gate", "--snapshot", inputs.snapshot, "--output-format", "json"]
    if inputs.base:
        argv += ["--base", inputs.base]
    if inputs.tier:
        argv += ["--tier", inputs.tier]
    if inputs.confidence_threshold:
        argv += ["--confidence-threshold", inputs.confidence_threshold]
    if inputs.rubric_focus and inputs.rubric_focus != "General":
        argv += ["--rubric-focus", inputs.rubric_focus]
    files = parse_file_paths(inputs.file_paths) or []
    if files:
        argv += ["--file-paths", *files]
    return argv


def run(
    inputs: Inputs,
    event: Event,
    *,
    git: GitRunner,
    gate: GateRunner,
    core_version: Optional[str] = None,
    draft_now: Optional[DraftCheck] = None,
) -> Result:
    policy, policy_warnings = resolve_unclear_policy(inputs.unclear_policy, inputs.fail_on_unclear)
    notes: List[Tuple[str, str]] = [("warning", w) for w in policy_warnings]
    event_shas = {
        "reviewed_sha": _sha_or_none(inputs.snapshot),
        "base_sha": event.base_sha,
        "head_sha": event.head_sha,
    }

    def finish(doc: Dict[str, Any]) -> Result:
        return Result(doc, decide_step(doc["gate"].get("outcome"), policy), notes)

    def not_run(reason: str, detail: str) -> Result:
        notes.append(("error", f"The council did not review this change ({reason}). {detail}"))
        return finish(
            authored_document(
                "not_run", reason, core_version=core_version, tier=inputs.tier, detail=detail, **event_shas
            )
        )

    if inputs.command and inputs.command != "gate":
        return not_run(
            "unsupported_command",
            f"`command: {inputs.command}` is not supported; this action runs `gate`. Remove the input.",
        )
    if inputs.command:
        notes.append(("warning", "`command` is deprecated and does nothing. Remove the input."))
    if inputs.snapshot.startswith("-") or inputs.base.startswith("-"):
        return not_run("invalid_input", "`snapshot` and `base` must be commits, not options.")
    files = parse_file_paths(inputs.file_paths)
    if files is None:
        return not_run(
            "invalid_input",
            "`file-paths` has unbalanced quotes or an entry that starts with `-`.",
        )
    if event.unreadable:
        return not_run(
            "event_unreadable",
            "This is a pull request run and its event payload has no readable head commit, "
            "so the result could not be tied to the pull request.",
        )

    # 1. A draft, when the caller asked to skip drafts.
    #    The event says what the pull request was when the run was triggered.
    #    A push followed at once by "ready for review" can leave only the
    #    push's run, whose event still says draft. So the skip needs GitHub to
    #    confirm the pull request is a draft now; without that, it is reviewed.
    if event.is_pr and event.draft and inputs.skip_draft.lower() in _TRUE:
        live = draft_now(event) if draft_now is not None else None
        if live is True:
            notes.append(("notice", "Draft pull request: the council was not asked (skip-draft)."))
            return finish(authored_document("not_applicable", "draft", **event_shas))
        if live is False:
            notes.append(("notice", "The pull request is no longer a draft: reviewing it."))
        else:
            notes.append((
                "warning",
                "Could not confirm with GitHub that the pull request is still a draft, so it is "
                "reviewed. Check the `github-token` input and its `pull-requests: read` permission.",
            ))

    # 2. On a pull request the subject must be the whole pull request.
    #    A plain head commit without `base` would review its last commit only.
    #    A merge commit qualifies only when it is the merge of this pull
    #    request's head: any other merge is diffed against an unrelated parent.
    if event.is_pr and not inputs.base and not files:
        commit = commit_and_parents(git, inputs.snapshot)
        if commit is not None and (len(commit) != 3 or commit[2] != event.head_sha):
            return not_run(
                "subject_incomplete",
                "On a pull request, `snapshot` must be the pull request's merge commit (the "
                "default, with `fetch-depth: 0` on checkout) or come with `base`. Otherwise "
                "only part of the pull request would be reviewed.",
            )

    # 3. No changed path the caller cares about.
    globs = parse_globs(inputs.paths)
    bad_globs = unsupported_globs(globs)
    if bad_globs:
        return not_run(
            "invalid_input",
            "`paths` supports `*`, `**`, `?` and a leading `!` only. Not supported: "
            + ", ".join(bad_globs[:5]),
        )
    if globs:
        changed = changed_paths(git, inputs.snapshot, inputs.base)
        if changed is None:
            return not_run(
                "changed_paths_unavailable",
                "`paths` is set and the changed files could not be listed. "
                "Check out with `fetch-depth: 0`.",
            )
        if not any_path_matches(changed, globs):
            notes.append(("notice", "No changed path matches `paths`: the council was not asked."))
            return finish(authored_document("not_applicable", "no_matching_paths", **event_shas))

    # 4. Ask the council.
    env = {"LLM_COUNCIL_STRUCTURED_FINDINGS": "false" if inputs.structured_findings.lower() in _FALSE else "true"}
    exit_code, stdout = gate(build_gate_argv(inputs), env)
    doc, problem = read_gate_output(stdout)
    if doc is None:
        hint = " This action needs llm-council-core 1.2.0 or later." if problem != "unknown_schema_version" else ""
        return not_run(problem, f"`llm-council gate` exited {exit_code} without a result this action can read.{hint}")

    # 5. On a pull request, the result must be about this pull request.
    #    A result that is already `not_run` keeps the gate's own reason.
    if event.is_pr and doc["gate"]["outcome"] != "not_run":
        g = doc["gate"]
        reported = g.get("head_sha") or g.get("reviewed_sha")
        if reported != event.head_sha:
            detail = (
                f"The result is about {reported or 'no commit'}, and the pull request head is "
                f"{event.head_sha}."
            )
            notes.append(("error", f"The council did not review this change (subject_mismatch). {detail}"))
            return finish(mark_not_run(doc, "subject_mismatch", detail))

    outcome = doc["gate"]["outcome"]
    reason = doc["gate"].get("outcome_reason")
    if outcome == "pass":
        notes.append(("notice", "LLM Council gate: pass."))
    elif outcome == "fail":
        notes.append(("error", "LLM Council gate: fail. The council found a blocking problem."))
    elif outcome == "inconclusive":
        level = "warning" if policy == "pass" else "error"
        notes.append((level, f"LLM Council gate: inconclusive ({reason}). The council reviewed; this is not a pass."))
    else:
        notes.append(("error", f"The council did not review this change ({reason})."))
    return finish(doc)


# --------------------------------------------------------------------------
# Outputs, summary, annotations
# --------------------------------------------------------------------------


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def outputs_for(doc: Dict[str, Any], result_path: str, step_exit: int) -> Dict[str, str]:
    gate = doc.get("gate") or {}
    diagnostics = doc.get("diagnostics") if isinstance(doc.get("diagnostics"), dict) else {}
    source = _text(diagnostics.get("verdict_source"))
    counts = diagnostics.get("findings_by_severity")
    out = {
        "result-path": result_path,
        "outcome": _text(gate.get("outcome")),
        "outcome-reason": _text(gate.get("outcome_reason")),
        "verdict": _text(doc.get("verdict")),
        "unclear-reason": _text(doc.get("unclear_reason")),
        "verdict-source": source,
        "coverage-status": _text(gate.get("coverage_status")),
        "verification-id": _text(doc.get("verification_id")),
        "reviewed-sha": _text(gate.get("reviewed_sha")),
        "head-sha": _text(gate.get("head_sha")),
        "base-sha": _text(gate.get("base_sha")),
        "core-version": _text(gate.get("core_version")),
        "schema-version": _text(gate.get("schema_version")),
        "confidence": _text(doc.get("confidence")),
        "exit-code": _text(gate.get("exit_code")),
        "transcript-path": _text(doc.get("transcript_location")),
        "step-exit": str(step_exit),
    }
    for severity in ("critical", "major", "minor"):
        # Unknown is not zero: counts exist only when the verdict was computed
        # from structured findings.
        known = source == "mechanical" and isinstance(counts, dict)
        out[f"findings-{severity}"] = _text(counts.get(severity, 0)) if known else ""
    out["summary"] = summary_line(doc)
    return out


def summary_line(doc: Dict[str, Any]) -> str:
    gate = doc.get("gate") or {}
    outcome, reason = _one_line(gate.get("outcome")), _one_line(gate.get("outcome_reason"))
    return f"LLM Council gate: {outcome}" + (f" ({reason})" if reason else "")


def _one_line(value: Any) -> str:
    """Printable, on one line, and unable to start a workflow command."""
    text = "".join(ch if ch.isprintable() else " " for ch in _text(value))
    return text.replace("::", ": :")[:200]


_HEADLINES = {
    "pass": "✅ LLM Council gate: pass",
    "fail": "❌ LLM Council gate: fail",
    "inconclusive": "⚠️ LLM Council gate: inconclusive",
    "not_run": "🚫 LLM Council gate: the council did not review this change",
    "not_applicable": "➖ LLM Council gate: not applicable",
}


def _cell(value: Any) -> str:
    text = _text(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    return text or "—"


def step_summary(doc: Dict[str, Any], outputs: Dict[str, str], unclear_policy: str) -> str:
    outcome = outputs["outcome"]
    lines = [f"## {_HEADLINES.get(outcome, 'LLM Council gate: ' + outcome)}", ""]
    rows = [
        ("Outcome", outcome),
        ("Reason", outputs["outcome-reason"]),
        ("Verdict", outputs["verdict"]),
        ("Verdict source", outputs["verdict-source"]),
        ("Findings (critical / major / minor)",
         " / ".join(outputs[f"findings-{s}"] or "unknown" for s in ("critical", "major", "minor"))
         if outputs["verdict-source"] else ""),
        ("Coverage", outputs["coverage-status"]),
        ("Reviewed commit", outputs["reviewed-sha"]),
        ("Head", outputs["head-sha"]),
        ("Base", outputs["base-sha"]),
        ("Confidence (telemetry, not a gate)", outputs["confidence"]),
        ("llm-council-core", outputs["core-version"]),
    ]
    lines += ["| | |", "|---|---|"]
    lines += [f"| {name} | {_cell(value)} |" for name, value in rows if value]
    if outcome == "inconclusive":
        lines += ["", f"`unclear-policy` is `{unclear_policy}`, so this step "
                  + ("passes." if unclear_policy == "pass" else "fails.")]
    if outcome == "not_run":
        lines += ["", "A review that did not happen always fails this step."]
    note = doc.get("action_note") or (doc.get("rationale") if doc.get("written_by") else "")
    if note:
        lines += ["", _text(note)]
    blocking = doc.get("blocking_issues")
    if isinstance(blocking, list) and blocking:
        lines += ["", "### Blocking issues", ""]
        for issue in blocking[:20]:
            if isinstance(issue, dict):
                where = _text(issue.get("file") or issue.get("location"))
                what = _text(issue.get("description") or issue.get("message") or issue.get("title"))
                lines.append(f"- {where + ': ' if where else ''}{what}".replace("\n", " "))
    return "\n".join(lines) + "\n"


def _escape_command(message: str) -> str:
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def write_outputs(path: str, outputs: Dict[str, str]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        for name, value in outputs.items():
            delimiter = "ghadelim_" + secrets.token_hex(16)
            handle.write(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def real_gate(argv: List[str], extra_env: Dict[str, str]) -> Tuple[int, str]:
    """Run the gate. stdout is the result; stderr goes to the log with
    workflow commands switched off, so nothing it prints can act on the run."""
    env = dict(os.environ)
    env.update(extra_env)
    token = "stop_" + secrets.token_hex(16)
    print(f"::group::llm-council gate\n::stop-commands::{token}", flush=True)
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, env=env, check=False)
        code, out = proc.returncode, proc.stdout.decode("utf-8", "replace")
    except OSError as exc:
        print(f"could not start llm-council: {type(exc).__name__}", flush=True)
        code, out = 127, ""
    finally:
        sys.stderr.flush()
        print(f"::{token}::\n::endgroup::", flush=True)
    return code, out


def live_draft_check(env: Dict[str, str]) -> DraftCheck:
    """Ask the GitHub API whether the pull request is a draft now."""

    def check(event: Event) -> Optional[bool]:
        token = env.get("INPUT_GITHUB_TOKEN", "").strip()
        api = (env.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
        if not token or not event.repo or not event.number or not api.startswith("https://"):
            return None
        request = urllib.request.Request(
            f"{api}/repos/{event.repo}/pulls/{event.number}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "llm-council-action",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - https only
                data = json.load(response)
        except (OSError, ValueError):
            return None
        draft = data.get("draft") if isinstance(data, dict) else None
        return draft if isinstance(draft, bool) else None

    return check


def installed_core_version() -> Optional[str]:
    try:
        from importlib.metadata import version

        return version("llm-council-core")
    except Exception:  # noqa: BLE001 - absent or unreadable is "unknown"
        return None


def main() -> int:
    env = os.environ
    inputs = Inputs.from_env(dict(env))
    event = Event.load(env.get("GITHUB_EVENT_NAME", ""), env.get("GITHUB_EVENT_PATH", ""))
    result = run(
        inputs,
        event,
        git=run_git,
        gate=real_gate,
        core_version=installed_core_version(),
        draft_now=live_draft_check(dict(env)),
    )

    result_path = os.path.join(env.get("RUNNER_TEMP") or ".", "council-gate-result.json")
    with open(result_path, "w", encoding="utf-8") as handle:
        json.dump(result.document, handle, indent=2)
        handle.write("\n")

    policy, _ = resolve_unclear_policy(inputs.unclear_policy, inputs.fail_on_unclear)
    outputs = outputs_for(result.document, result_path, result.step_exit)
    gate = result.document["gate"]
    outputs["artifact-name"] = "council-gate-" + (
        _sha_or_none(gate.get("head_sha")) or _sha_or_none(gate.get("reviewed_sha")) or "unknown"
    )
    if env.get("GITHUB_OUTPUT"):
        write_outputs(env["GITHUB_OUTPUT"], outputs)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(step_summary(result.document, outputs, policy))
    for level, message in result.annotations:
        print(f"::{level}::{_escape_command(message)}", flush=True)
    print(outputs["summary"], flush=True)
    # The enforcing step fails the job, after the result has been uploaded.
    return 0


if __name__ == "__main__":
    sys.exit(main())
