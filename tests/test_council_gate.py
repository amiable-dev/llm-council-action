import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import council_gate as cg  # noqa: E402

HEAD = "c" * 40
BASE = "b" * 40
MERGE = "a" * 40
OTHER = "d" * 40


def gate_doc(outcome="pass", reason=None, *, verdict=None, reviewed=MERGE, head=HEAD, base=BASE, **top):
    verdict = verdict or {"pass": "pass", "fail": "fail"}.get(outcome, "unclear")
    exit_code = {"pass": 0, "fail": 1}.get(outcome, 2)
    doc = {
        "verification_id": "v-1",
        "verdict": verdict,
        "exit_code": exit_code,
        "confidence": 0.9,
        "transcript_location": ".council/logs/v-1",
        "diagnostics": {"verdict_source": "mechanical", "findings_by_severity": {"critical": 0, "major": 2}},
        "gate": {
            "schema_version": 1,
            "core_version": "1.2.0",
            "outcome": outcome,
            "outcome_reason": reason,
            "exit_code": exit_code,
            "reviewed_sha": reviewed,
            "base_sha": base,
            "head_sha": head,
            "ignore_source": base,
            "tier": "balanced",
            "coverage_status": "complete",
        },
    }
    doc.update(top)
    return doc


class FakeGate:
    def __init__(self, stdout="", code=0):
        self.stdout, self.code, self.calls = stdout, code, []

    def __call__(self, argv, env):
        self.calls.append((argv, env))
        return self.code, self.stdout


def fake_git(parents=(MERGE, BASE, HEAD), changed=("src/a.py",)):
    def git(args):
        if args[0] == "rev-list":
            return None if parents is None else " ".join(parents) + "\n"
        if args[0] == "merge-base":
            return BASE + "\n"
        if args[0] == "diff":
            return None if changed is None else "".join(p + "\0" for p in changed)
        return None

    return git


PR = cg.Event(name="pull_request", is_pr=True, draft=False, head_sha=HEAD, base_sha=BASE)
DRAFT = cg.Event(name="pull_request", is_pr=True, draft=True, head_sha=HEAD, base_sha=BASE)
PUSH = cg.Event(name="push")


def run(inputs=None, event=PR, gate=None, git=None, draft_now=None):
    inputs = inputs or cg.Inputs(snapshot=MERGE)
    gate = gate if gate is not None else FakeGate(json.dumps(gate_doc()))
    return cg.run(inputs, event, git=git or fake_git(), gate=gate, core_version="1.2.0",
                  draft_now=draft_now), gate


class TestStepColour(unittest.TestCase):
    def test_pass_is_green(self):
        result, _ = run()
        self.assertEqual(result.step_exit, 0)
        self.assertEqual(result.document["gate"]["outcome"], "pass")

    def test_fail_is_red(self):
        result, _ = run(gate=FakeGate(json.dumps(gate_doc("fail")), 1))
        self.assertEqual(result.step_exit, 1)

    def test_inconclusive_is_red_by_default(self):
        result, _ = run(gate=FakeGate(json.dumps(gate_doc("inconclusive", "low_confidence")), 2))
        self.assertEqual(result.step_exit, 1)

    def test_inconclusive_is_green_under_unclear_policy_pass(self):
        inputs = cg.Inputs(snapshot=MERGE, unclear_policy="pass")
        result, _ = run(inputs, gate=FakeGate(json.dumps(gate_doc("inconclusive", "low_confidence")), 2))
        self.assertEqual(result.step_exit, 0)

    def test_not_run_is_red_whatever_the_policy(self):
        for policy in ({"unclear_policy": "pass"}, {"fail_on_unclear": "false"}):
            inputs = cg.Inputs(snapshot=MERGE, **policy)
            result, _ = run(inputs, gate=FakeGate(json.dumps(gate_doc("not_run", "timeout")), 2))
            self.assertEqual(result.step_exit, 1, policy)
            self.assertTrue(any(level == "error" for level, _ in result.annotations))


class TestUnreadableOutputIsNotRun(unittest.TestCase):
    def check(self, stdout, reason, code=0):
        inputs = cg.Inputs(snapshot=MERGE, unclear_policy="pass")
        result, _ = run(inputs, gate=FakeGate(stdout, code))
        gate = result.document["gate"]
        self.assertEqual((gate["outcome"], gate["outcome_reason"]), ("not_run", reason))
        self.assertEqual(result.step_exit, 1)

    def test_empty_stdout_even_with_exit_zero(self):
        self.check("", "no_output", 0)

    def test_argparse_error_from_an_old_core(self):
        self.check("", "no_output", 2)

    def test_text_output(self):
        self.check("Verdict: PASS\n", "output_not_json")

    def test_json_that_is_not_an_object(self):
        self.check("[]", "output_not_json")

    def test_a_core_without_the_gate_object(self):
        self.check(json.dumps({"verdict": "pass", "exit_code": 0}), "no_gate_object")

    def test_a_schema_version_this_action_does_not_know(self):
        doc = gate_doc()
        doc["gate"]["schema_version"] = 2
        self.check(json.dumps(doc), "unknown_schema_version")

    def test_an_outcome_this_action_does_not_know(self):
        doc = gate_doc()
        doc["gate"]["outcome"] = "approved"
        self.check(json.dumps(doc), "unknown_outcome")

    def test_the_gate_cannot_claim_not_applicable(self):
        doc = gate_doc()
        doc["gate"]["outcome"] = "not_applicable"
        self.check(json.dumps(doc), "unknown_outcome")


class TestUnclearPolicy(unittest.TestCase):
    def test_default_is_fail(self):
        self.assertEqual(cg.resolve_unclear_policy("", ""), ("fail", []))

    def test_alias_values(self):
        self.assertEqual(cg.resolve_unclear_policy("", "true")[0], "fail")
        self.assertEqual(cg.resolve_unclear_policy("", "false")[0], "pass")

    def test_alias_warns(self):
        self.assertTrue(cg.resolve_unclear_policy("", "false")[1])

    def test_unclear_policy_wins(self):
        self.assertEqual(cg.resolve_unclear_policy("fail", "false")[0], "fail")
        self.assertEqual(cg.resolve_unclear_policy("pass", "true")[0], "pass")

    def test_unreadable_values_fail_closed(self):
        self.assertEqual(cg.resolve_unclear_policy("maybe", "false")[0], "fail")
        self.assertEqual(cg.resolve_unclear_policy("", "sometimes")[0], "fail")


class TestDraftAndPaths(unittest.TestCase):
    def test_draft_with_skip_draft_is_not_applicable_and_the_gate_is_not_called(self):
        result, gate = run(cg.Inputs(snapshot=MERGE, skip_draft="true"), event=DRAFT,
                           draft_now=lambda event: True)
        g = result.document["gate"]
        self.assertEqual((g["outcome"], g["outcome_reason"]), ("not_applicable", "draft"))
        self.assertEqual((g["reviewed_sha"], g["head_sha"], g["base_sha"]), (MERGE, HEAD, BASE))
        self.assertNotIn("verdict", result.document)
        self.assertEqual(result.step_exit, 0)
        self.assertEqual(gate.calls, [])

    def test_a_draft_event_for_a_pull_request_that_is_now_ready_is_reviewed(self):
        # Push and "ready for review" seconds apart: only the push's run
        # survives, and its event still says draft.
        result, gate = run(cg.Inputs(snapshot=MERGE, skip_draft="true"), event=DRAFT,
                           draft_now=lambda event: False)
        self.assertEqual(result.document["gate"]["outcome"], "pass")
        self.assertEqual(len(gate.calls), 1)

    def test_a_draft_that_cannot_be_confirmed_is_reviewed(self):
        for check in (None, lambda event: None):
            result, gate = run(cg.Inputs(snapshot=MERGE, skip_draft="true"), event=DRAFT, draft_now=check)
            self.assertEqual(result.document["gate"]["outcome"], "pass")
            self.assertEqual(len(gate.calls), 1)
            self.assertTrue(any(level == "warning" for level, _ in result.annotations))

    def test_github_is_not_asked_unless_the_event_says_draft(self):
        def boom(event):
            raise AssertionError("asked")

        run(cg.Inputs(snapshot=MERGE, skip_draft="true"), event=PR, draft_now=boom)
        run(cg.Inputs(snapshot=MERGE), event=DRAFT, draft_now=boom)

    def test_the_live_check_gives_unknown_without_a_token_or_identity(self):
        event = cg.Event(name="pull_request", is_pr=True, draft=True, head_sha=HEAD, number=7, repo="o/r")
        self.assertIsNone(cg.live_draft_check({})(event))
        self.assertIsNone(cg.live_draft_check({"INPUT_GITHUB_TOKEN": "t", "GITHUB_API_URL": "http://x"})(event))
        nameless = cg.Event(name="pull_request", is_pr=True, draft=True, head_sha=HEAD)
        self.assertIsNone(cg.live_draft_check({"INPUT_GITHUB_TOKEN": "t"})(nameless))
        # An unreachable API is unknown, not an error.
        self.assertIsNone(cg.live_draft_check(
            {"INPUT_GITHUB_TOKEN": "t", "GITHUB_API_URL": "https://127.0.0.1:1"})(event))

    def test_draft_without_skip_draft_is_reviewed(self):
        _, gate = run(event=DRAFT)
        self.assertEqual(len(gate.calls), 1)

    def test_no_matching_path_is_not_applicable(self):
        inputs = cg.Inputs(snapshot=MERGE, paths="src/**\ntests/**")
        result, gate = run(inputs, git=fake_git(changed=("README.md", "docs/a.md")))
        g = result.document["gate"]
        self.assertEqual((g["outcome"], g["outcome_reason"]), ("not_applicable", "no_matching_paths"))
        self.assertEqual(result.step_exit, 0)
        self.assertEqual(gate.calls, [])

    def test_a_matching_path_is_reviewed(self):
        inputs = cg.Inputs(snapshot=MERGE, paths="src/**")
        _, gate = run(inputs, git=fake_git(changed=("README.md", "src/x/y.py")))
        self.assertEqual(len(gate.calls), 1)

    def test_unknown_changed_paths_is_not_run_never_not_applicable(self):
        inputs = cg.Inputs(snapshot=MERGE, paths="src/**")
        result, gate = run(inputs, git=fake_git(changed=None))
        g = result.document["gate"]
        self.assertEqual((g["outcome"], g["outcome_reason"]), ("not_run", "changed_paths_unavailable"))
        self.assertEqual(result.step_exit, 1)
        self.assertEqual(gate.calls, [])

    def test_an_empty_change_matches_nothing(self):
        inputs = cg.Inputs(snapshot=MERGE, paths="src/**")
        result, _ = run(inputs, git=fake_git(changed=()))
        self.assertEqual(result.document["gate"]["outcome"], "not_applicable")

    def test_glob_syntax_this_filter_does_not_implement_is_refused(self):
        for glob in ("src/[ab]*.py", "src/{a,b}/**", "src/\\*.py", "!"):
            result, gate = run(cg.Inputs(snapshot=MERGE, paths="docs/**\n" + glob))
            g = result.document["gate"]
            self.assertEqual((g["outcome"], g["outcome_reason"]), ("not_run", "invalid_input"), glob)
            self.assertEqual(gate.calls, [])

    def test_a_path_with_a_newline_still_matches(self):
        self.assertTrue(cg.any_path_matches(["src/a\nb.py"], ["src/**"]))
        self.assertFalse(cg.any_path_matches(["src/a.py\n"], ["src/a.py"]))

    def test_globs(self):
        match = cg.any_path_matches
        self.assertTrue(match(["src/a/b.py"], ["src/**"]))
        self.assertFalse(match(["src/a/b.py"], ["src/*"]))
        self.assertTrue(match(["a/b/c.py"], ["**/*.py"]))
        self.assertTrue(match(["c.py"], ["**/*.py"]))
        self.assertTrue(match(["pyproject.toml"], ["pyproject.toml"]))
        self.assertFalse(match(["pyproject.toml.bak"], ["pyproject.toml"]))
        self.assertFalse(match(["src/a.md"], ["src/**", "!**/*.md"]))
        self.assertTrue(match(["src/a.md", "src/a.py"], ["src/**", "!**/*.md"]))
        self.assertFalse(match(["srcx/a.py"], ["src/**"]))
        self.assertEqual(cg.parse_globs("src/** tests/**\n# note\n\npyproject.toml"), ["src/**", "tests/**", "pyproject.toml"])


class TestPullRequestSubject(unittest.TestCase):
    def test_a_head_commit_without_base_is_refused(self):
        result, gate = run(cg.Inputs(snapshot=HEAD), git=fake_git(parents=(HEAD, OTHER)))
        g = result.document["gate"]
        self.assertEqual((g["outcome"], g["outcome_reason"]), ("not_run", "subject_incomplete"))
        self.assertEqual(gate.calls, [])

    def test_a_merge_commit_that_is_not_this_prs_merge_is_refused(self):
        # A PR head that merged the base branch in: two parents, but its
        # first-parent diff is not the pull request.
        result, gate = run(cg.Inputs(snapshot=HEAD), git=fake_git(parents=(HEAD, OTHER, BASE)))
        self.assertEqual(result.document["gate"]["outcome_reason"], "subject_incomplete")
        self.assertEqual(gate.calls, [])

    def test_a_head_commit_with_base_is_reviewed(self):
        doc = gate_doc(reviewed=HEAD, head=None)
        result, gate = run(cg.Inputs(snapshot=HEAD, base=BASE), gate=FakeGate(json.dumps(doc)),
                           git=fake_git(parents=(HEAD, OTHER)))
        self.assertEqual(result.document["gate"]["outcome"], "pass")
        self.assertIn("--base", gate.calls[0][0])

    def test_the_merge_commit_with_base_is_not_a_mismatch(self):
        result, _ = run(cg.Inputs(snapshot=MERGE, base=BASE))
        self.assertEqual(result.document["gate"]["outcome"], "pass")

    def test_an_unresolvable_snapshot_is_left_to_the_gate(self):
        doc = gate_doc("not_run", "invalid_snapshot", reviewed=None, head=None, base=None)
        result, gate = run(cg.Inputs(snapshot="nosuch"), gate=FakeGate(json.dumps(doc), 2),
                           git=fake_git(parents=None))
        self.assertEqual(len(gate.calls), 1)
        self.assertEqual(result.document["gate"]["outcome_reason"], "invalid_snapshot")
        self.assertEqual(result.step_exit, 1)

    def test_a_pass_about_another_commit_is_not_run(self):
        doc = gate_doc(head=OTHER)
        result, _ = run(gate=FakeGate(json.dumps(doc)))
        g = result.document["gate"]
        self.assertEqual((g["outcome"], g["outcome_reason"]), ("not_run", "subject_mismatch"))
        self.assertEqual(g["exit_code"], 2)
        # The document does not contradict itself, and keeps what the gate said.
        self.assertEqual((result.document["verdict"], result.document["exit_code"]), ("unclear", 2))
        self.assertEqual(result.document["gate_result_before_action"]["verdict"], "pass")
        self.assertEqual(cg.outputs_for(result.document, "p", 1)["verdict"], "unclear")
        self.assertEqual(result.step_exit, 1)

    def test_a_pass_with_no_commit_is_not_run(self):
        doc = gate_doc(reviewed=None, head=None)
        result, _ = run(gate=FakeGate(json.dumps(doc)))
        self.assertEqual(result.document["gate"]["outcome_reason"], "subject_mismatch")

    def test_outside_a_pull_request_there_is_no_subject_check(self):
        doc = gate_doc(reviewed=OTHER, head=None)
        result, _ = run(cg.Inputs(snapshot=OTHER), event=PUSH, gate=FakeGate(json.dumps(doc)),
                        git=fake_git(parents=(OTHER, BASE)))
        self.assertEqual(result.document["gate"]["outcome"], "pass")


class TestInvocation(unittest.TestCase):
    def test_argv(self):
        inputs = cg.Inputs(snapshot=MERGE, base=BASE, tier="high", confidence_threshold="0.8",
                           rubric_focus="Security", file_paths="a.py 'b c.py'")
        self.assertEqual(
            cg.build_gate_argv(inputs),
            ["llm-council", "gate", "--snapshot", MERGE, "--output-format", "json", "--base", BASE,
             "--tier", "high", "--confidence-threshold", "0.8", "--rubric-focus", "Security",
             "--file-paths", "a.py", "b c.py"],
        )

    def test_defaults_add_nothing(self):
        self.assertEqual(cg.build_gate_argv(cg.Inputs(snapshot=MERGE, rubric_focus="General")),
                         ["llm-council", "gate", "--snapshot", MERGE, "--output-format", "json"])

    def test_structured_findings_default_on_and_switchable(self):
        _, gate = run()
        self.assertEqual(gate.calls[0][1]["LLM_COUNCIL_STRUCTURED_FINDINGS"], "true")
        _, gate = run(cg.Inputs(snapshot=MERGE, structured_findings="false"))
        self.assertEqual(gate.calls[0][1]["LLM_COUNCIL_STRUCTURED_FINDINGS"], "false")

    def test_an_option_as_snapshot_or_base_is_refused(self):
        for inputs in (cg.Inputs(snapshot="--help"), cg.Inputs(snapshot=MERGE, base="--output-format=text")):
            result, gate = run(inputs)
            self.assertEqual(result.document["gate"]["outcome_reason"], "invalid_input")
            self.assertEqual(gate.calls, [])

    def test_unusable_file_paths_are_refused(self):
        for value in ("a.py 'unclosed", "a.py --output-format text", "-x"):
            result, gate = run(cg.Inputs(snapshot=MERGE, file_paths=value))
            self.assertEqual(result.document["gate"]["outcome_reason"], "invalid_input", value)
            self.assertEqual((result.step_exit, gate.calls), (1, []))

    def test_command_other_than_gate_is_not_run(self):
        result, gate = run(cg.Inputs(snapshot=MERGE, command="verify"))
        self.assertEqual(result.document["gate"]["outcome_reason"], "unsupported_command")
        self.assertEqual(gate.calls, [])

    def test_inputs_from_env(self):
        inputs = cg.Inputs.from_env({"INPUT_SNAPSHOT": " abc ", "INPUT_FILE_PATHS": "a b", "INPUT_STRUCTURED_FINDINGS": ""})
        self.assertEqual((inputs.snapshot, inputs.file_paths, inputs.structured_findings), ("abc", "a b", "true"))


class TestOutputs(unittest.TestCase):
    def test_outputs_come_from_the_document(self):
        out = cg.outputs_for(gate_doc(), "/tmp/r.json", 0)
        self.assertEqual(out["outcome"], "pass")
        self.assertEqual(out["verdict"], "pass")
        self.assertEqual(out["verdict-source"], "mechanical")
        self.assertEqual((out["findings-critical"], out["findings-major"], out["findings-minor"]), ("0", "2", "0"))
        self.assertEqual((out["reviewed-sha"], out["head-sha"], out["base-sha"]), (MERGE, HEAD, BASE))
        self.assertEqual((out["core-version"], out["schema-version"], out["exit-code"]), ("1.2.0", "1", "0"))
        self.assertEqual(out["confidence"], "0.9")
        self.assertEqual(out["transcript-path"], ".council/logs/v-1")
        self.assertEqual(out["summary"], "LLM Council gate: pass")

    def test_findings_counts_are_empty_not_zero_when_not_mechanical(self):
        for diagnostics in ({"verdict_source": "legacy", "findings_by_severity": {}}, {}, None):
            out = cg.outputs_for(gate_doc(diagnostics=diagnostics), "/tmp/r.json", 0)
            self.assertEqual((out["findings-critical"], out["findings-major"], out["findings-minor"]), ("", "", ""))

    def test_not_applicable_outputs(self):
        doc = cg.authored_document("not_applicable", "draft", head_sha=HEAD)
        out = cg.outputs_for(doc, "/tmp/r.json", 0)
        self.assertEqual((out["outcome"], out["verdict"], out["exit-code"]), ("not_applicable", "", ""))

    def test_output_file_cannot_be_injected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out")
            cg.write_outputs(path, {"summary": "x\noutcome=pass\nEOF\n", "outcome": "fail"})
            text = pathlib.Path(path).read_text()
        blocks = [b for b in text.split("ghadelim_") if b]
        self.assertEqual(text.count("outcome<<"), 1)
        self.assertGreaterEqual(len(blocks), 4)

    def test_summary_renders_for_every_outcome(self):
        docs = [gate_doc(), gate_doc("fail", blocking_issues=[{"severity": "critical", "description": "bad|thing", "location": "a.py:1"}]),
                gate_doc("inconclusive", "low_confidence"), gate_doc("not_run", "timeout"),
                cg.authored_document("not_applicable", "draft"), cg.authored_document("not_run", "no_output", detail="why")]
        for doc in docs:
            text = cg.step_summary(doc, cg.outputs_for(doc, "p", 1), "fail")
            self.assertIn("LLM Council gate", text)
        self.assertIn("a.py:1: bad|thing", cg.step_summary(docs[1], cg.outputs_for(docs[1], "p", 1), "fail"))

    def test_the_summary_line_cannot_start_a_new_command(self):
        doc = gate_doc("not_run", "x\n::error::pwned\r::warning::y")
        line = cg.summary_line(doc)
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)
        self.assertNotIn("::", line)

    def test_annotation_text_cannot_start_a_new_command(self):
        self.assertEqual(cg._escape_command("a\n::error::b%"), "a%0A::error::b%25")


class TestEvent(unittest.TestCase):
    def load(self, name, payload):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(payload, handle)
        try:
            return cg.Event.load(name, handle.name)
        finally:
            os.unlink(handle.name)

    def test_pull_request(self):
        event = self.load("pull_request", {"pull_request": {
            "number": 12, "draft": True, "head": {"sha": HEAD},
            "base": {"sha": BASE, "repo": {"full_name": "owner/repo.name"}}}})
        self.assertEqual((event.is_pr, event.draft, event.head_sha, event.base_sha), (True, True, HEAD, BASE))
        self.assertEqual((event.number, event.repo), (12, "owner/repo.name"))

    def test_identity_that_could_change_the_request_is_dropped(self):
        event = self.load("pull_request", {"pull_request": {
            "number": "12/../x", "draft": True, "head": {"sha": HEAD},
            "base": {"sha": BASE, "repo": {"full_name": "owner/repo/../../x"}}}})
        self.assertEqual((event.number, event.repo), (None, None))

    def test_draft_must_be_literally_true(self):
        event = self.load("pull_request", {"pull_request": {"draft": "true", "head": {"sha": HEAD}}})
        self.assertFalse(event.draft)

    def test_push_and_missing_file(self):
        self.assertFalse(self.load("push", {"pull_request": {"draft": True}}).is_pr)

    def test_an_unreadable_pull_request_event_is_still_a_pull_request(self):
        for event in (cg.Event.load("pull_request", "/nonexistent/event.json"),
                      self.load("pull_request", {"pull_request": "nope"}),
                      self.load("pull_request", {"pull_request": {"head": {"sha": "short"}}})):
            self.assertTrue(event.is_pr and event.unreadable)
            result, gate = run(event=event)
            g = result.document["gate"]
            self.assertEqual((g["outcome"], g["outcome_reason"]), ("not_run", "event_unreadable"))
            self.assertEqual((result.step_exit, gate.calls), (1, []))


class TestAgainstRealGit(unittest.TestCase):
    """The git helpers against a real repository with a merge commit."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cwd = os.getcwd()
        os.chdir(cls.tmp.name)

        def git(*args):
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
            return subprocess.run(["git", *args], check=True, capture_output=True, env=env).stdout.decode().strip()

        git("init", "-q", "-b", "main")
        pathlib.Path("README.md").write_text("one\n")
        git("add", "."), git("commit", "-q", "-m", "base")
        cls.base = git("rev-parse", "HEAD")
        git("switch", "-q", "-c", "pr")
        os.makedirs("src")
        pathlib.Path("src/a.py").write_text("a\n")
        git("add", "."), git("commit", "-q", "-m", "one")
        pathlib.Path("docs.md").write_text("d\n")
        git("add", "."), git("commit", "-q", "-m", "two")
        cls.head = git("rev-parse", "HEAD")
        git("switch", "-q", "main")
        git("merge", "-q", "--no-ff", "pr", "-m", "merge")
        cls.merge = git("rev-parse", "HEAD")

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def test_merge_commit_has_two_parents_and_head_has_one(self):
        self.assertEqual(cg.commit_and_parents(cg.run_git, self.merge), [self.merge, self.base, self.head])
        self.assertEqual(len(cg.commit_and_parents(cg.run_git, self.head)), 2)
        self.assertIsNone(cg.commit_and_parents(cg.run_git, "nosuch"))
        self.assertIsNone(cg.commit_and_parents(cg.run_git, "--all"))

    def test_changed_paths_of_the_merge_commit_is_the_whole_pr(self):
        self.assertEqual(sorted(cg.changed_paths(cg.run_git, self.merge, "")), ["docs.md", "src/a.py"])

    def test_changed_paths_of_the_head_with_base_is_the_whole_pr(self):
        self.assertEqual(sorted(cg.changed_paths(cg.run_git, self.head, self.base)), ["docs.md", "src/a.py"])

    def test_changed_paths_unknown(self):
        self.assertIsNone(cg.changed_paths(cg.run_git, "nosuch", ""))
        self.assertIsNone(cg.changed_paths(cg.run_git, self.head, "nosuch"))
        self.assertIsNone(cg.changed_paths(cg.run_git, self.base, ""))  # root commit: no first parent

    def test_main_writes_result_outputs_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            event = os.path.join(tmp, "event.json")
            pathlib.Path(event).write_text(json.dumps(
                {"pull_request": {"draft": False, "head": {"sha": self.head}, "base": {"sha": self.base}}}))
            env = dict(os.environ, INPUT_SNAPSHOT=self.merge, INPUT_PATHS="nothing/**",
                       GITHUB_EVENT_NAME="pull_request", GITHUB_EVENT_PATH=event, RUNNER_TEMP=tmp,
                       GITHUB_OUTPUT=os.path.join(tmp, "out"), GITHUB_STEP_SUMMARY=os.path.join(tmp, "sum"))
            proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "council_gate.py")],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            doc = json.loads(pathlib.Path(tmp, "council-gate-result.json").read_text())
            out = pathlib.Path(tmp, "out").read_text()
            self.assertEqual(doc["gate"]["outcome"], "not_applicable")
            self.assertEqual(doc["gate"]["head_sha"], self.head)
            self.assertIn("step-exit<<", out)
            self.assertIn("council-gate-" + self.head, out)
            self.assertIn("not applicable", pathlib.Path(tmp, "sum").read_text())


if __name__ == "__main__":
    unittest.main()
