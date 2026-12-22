"""Every document this action writes must validate against the schema that
ships in the pinned llm-council-core. Skipped when core or jsonschema is not
installed; CI installs both."""

import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import council_gate as cg  # noqa: E402

try:
    import jsonschema
    from llm_council.verification.gate_contract import load_schema
except ImportError:  # pragma: no cover
    jsonschema = None

A, B, C = "a" * 40, "b" * 40, "c" * 40


@unittest.skipIf(jsonschema is None, "needs llm-council-core>=1.2.0 and jsonschema")
class TestSchemaContract(unittest.TestCase):
    def assert_valid(self, doc):
        errors = [e.message for e in jsonschema.Draft202012Validator(load_schema()).iter_errors(doc)]
        self.assertEqual(errors, [], json.dumps(doc, indent=1))

    def test_not_applicable_documents(self):
        for reason in ("draft", "no_matching_paths"):
            self.assert_valid(cg.authored_document("not_applicable", reason, reviewed_sha=A, base_sha=B, head_sha=C))
            self.assert_valid(cg.authored_document("not_applicable", reason))

    def test_not_run_documents(self):
        self.assert_valid(cg.authored_document("not_run", "no_output", core_version="1.2.0", tier="high", detail="x"))
        self.assert_valid(cg.authored_document("not_run", "subject_incomplete", reviewed_sha=A))

    def test_a_gate_pass_marked_as_subject_mismatch(self):
        doc = {
            "verification_id": "v", "verdict": "pass", "exit_code": 0,
            "gate": {"schema_version": 1, "core_version": "1.2.0", "outcome": "pass", "outcome_reason": None,
                     "exit_code": 0, "reviewed_sha": A, "base_sha": B, "head_sha": C, "ignore_source": B,
                     "tier": "balanced", "coverage_status": "complete"},
        }
        self.assert_valid(doc)
        self.assert_valid(cg.mark_not_run(doc, "subject_mismatch", "x"))


if __name__ == "__main__":
    unittest.main()
