"""Regression tests for independent repair, evidence reuse and local patch constraints."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from protocol_audit.model_agents import ModelAgents
from protocol_audit.model_client import ModelClient, ModelError
from protocol_audit.project_verification import human_review, pending_reviews, verify_review
from protocol_audit.repair_agent import select_finding
from protocol_audit.review import repair_review, review_submission, revise_review

QUOTE = "The value must be positive."


class RepairAgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "out"
        self.source = self.root / "parser.py"
        self.original = "# 参数\r\ndef value():\r\n    return 0\r\n\r\n# end"
        self.source.write_bytes(self.original.encode())
        self.rfc = self.root / "rfc99999.txt"
        self.rfc.write_text(f"1.2 Values\n{QUOTE}", encoding="utf-8")
        self.agents = ModelAgents(ModelClient("https://example.test/v1", "unit-test"))
        self.requests = []
        self.replacement = "    return 1"
        self.failure = None
        self.opinion = {
            "syntax": "pass", "syntax_reason": "Valid indentation and return.", "syntax_check": "",
            "rfc": "pass", "rfc_reason": "One is positive.", "rfc_check": "",
            "impact": "pass", "impact_reason": "Same return type.", "impact_check": "",
            "score": "91", "explanation": "The returned integer meets the requirement.", "human_check": "",
        }
        stub = patch.object(ModelClient, "send", side_effect=self.respond)
        stub.start()
        self.addCleanup(stub.stop)

    def respond(self, request):
        payload = json.loads(request.data)
        name = payload["tool_choice"]["function"]["name"]
        context = json.loads(payload["messages"][-1]["content"])
        self.requests.append((name, context))
        if name == self.failure:
            raise ModelError("connection interrupted")
        replies = {
            "assess_patch": self.opinion,
            "select_review_window": {"id": "w1", "reason": "source"},
            "assess_source": {
                "status": "potential_deviation", "problem_type": "field_handling",
                "reason": "zero", "rfc_quote": QUOTE, "first_line": "3", "last_line": "3",
            },
            "propose_correction": {
                "decision": "candidate", "replacement": self.replacement, "reason": "positive",
                "experience_id": "",
            },
        }
        function = {"name": name, "arguments": json.dumps(replies[name])}
        return {"choices": [{"message": {"tool_calls": [{"type": "function", "function": function}]}}]}

    def review(self, **kwargs):
        return review_submission(self.workspace, self.source, self.rfc, "1.2", "Protocol", self.agents, **kwargs)

    def verify_positive(self, run):
        paths = []
        for n in (0, 1):
            path = self.root / f"result{n}.xml"
            failed = "" if n else "<failure/>"
            path.write_text('<testsuite><testcase name="target"><properties>'
                            f'<property name="observed" value="{n}"/></properties>{failed}</testcase>'
                            '<testcase name="control"/></testsuite>', encoding="utf-8")
            paths.append(path)
        criteria = self.root / "criteria.json"
        criteria.write_text(json.dumps({"rule_id": "rfc99999:1.2", "rfc_quote": QUOTE,
                                        "targets": {"target": {"op": "gt", "value": 0}}}), encoding="utf-8")
        with patch.object(ModelClient, "from_env", side_effect=ModelError("offline")):
            return verify_review(self.workspace, run, run / "candidate/parser.py", *paths, "target", criteria=criteria)

    def test_independent_review_sees_actual_code_and_overrides_old_point_formula(self):
        result = self.review()
        run = Path(result["path"])
        name, context = self.requests[-1]
        self.assertEqual(name, "assess_patch")
        self.assertIn("return 0", context["original"]["text"])
        self.assertIn("return 1", context["candidate"]["text"])
        self.assertIn("def value", context["candidate"]["text"])
        self.assertIn(QUOTE, context["rfc"]["text"])
        self.assertIn("+    return 1", context["diff"])
        self.assertNotIn("candidate_reason", context)
        self.assertEqual(set(result["patch_review"]["checks"]), {"syntax", "rfc", "impact"})
        self.assertEqual(result["confidence"]["score"], 91)
        self.assertFalse(result["confidence"]["requires_human_review"])
        self.assertEqual(pending_reviews(self.workspace), [])
        # One target, one control, external report. The old policy would give 70.
        verified = self.verify_positive(run)
        self.assertTrue(verified["archived"])
        self.assertEqual(verified["confidence"]["score"], 91)
        self.assertEqual(verified["human_review"]["state"], "not_required")
        self.assertFalse(self.verify_positive(run)["archived"])
        self.assertEqual(sum(name == "assess_patch" for name, _ in self.requests), 1)

    def test_low_score_surfaces_actions_before_and_after_verification(self):
        self.opinion.update(score="69", human_check="Check that callers accept 1 instead of 0.")
        run = Path(self.review()["path"])
        queue, = pending_reviews(self.workspace)
        self.assertEqual(queue["state"], "awaiting_verification")
        confidence = queue["confidence"]
        self.assertEqual(confidence["score"], 69)
        self.assertEqual(confidence["location"]["candidate_lines"], [3, 3])
        self.assertEqual(confidence["location"]["file"], "parser.py")
        self.assertEqual(confidence["human_checks"][0]["action"], self.opinion["human_check"])
        self.assertEqual(human_review(self.workspace, run)["confidence"], confidence)
        with self.assertRaisesRegex(ValueError, "Verify"):
            human_review(self.workspace, run, "approved", "test", "too early")
        self.assertEqual(verify_review(self.workspace, run)["status"], "inconclusive")
        self.assertEqual(pending_reviews(self.workspace), [queue])
        verified = self.verify_positive(run)
        self.assertFalse(verified["archived"])
        queue, = pending_reviews(self.workspace)
        self.assertEqual(queue["state"], "pending")
        self.assertEqual(queue["confidence"], confidence)

    def test_unresolved_checks_require_review_even_with_high_score(self):
        for axis, verdict in (("syntax", "uncertain"), ("rfc", "fail"), ("impact", "uncertain")):
            self.opinion[axis] = verdict
            self.opinion[axis + "_check"] = "Verify this assumption at line 3."
            report = self.review()
            self.assertTrue(report["confidence"]["requires_human_review"])
            self.assertEqual(report["confidence"]["score"], 91)
            self.assertEqual(self.verify_positive(Path(report["path"]))["human_review"]["state"], "pending")
            self.opinion[axis] = "pass"
            self.opinion[axis + "_check"] = ""

    def test_missing_or_invalid_model_response_does_not_auto_accept(self):
        for failure in ("assess_patch", None):
            self.failure = failure
            self.opinion["score"] = "101"
            report = self.review()
            self.assertEqual(report["patch_review"]["status"], "unavailable")
            self.assertIsNone(report["confidence"]["score"])
            self.assertEqual(len(report["confidence"]["human_checks"]), 3)
            self.assertFalse(self.verify_positive(Path(report["path"]))["archived"])

    def test_high_score_cannot_approve_missing_evidence(self):
        run = Path(self.review()["path"])
        result = verify_review(self.workspace, run)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["human_review"]["state"], "blocked")
        self.assertFalse(result["archived"])
        with self.assertRaises(ValueError):
            human_review(self.workspace, run, "approved", "test", "not verified")

    def test_review_context_at_end_of_large_source(self):
        from protocol_audit.patch_review import _excerpt

        snippet = _excerpt("ignored\n" * 3000 + "return 1", 3001, 3001)
        self.assertTrue(snippet["partial"])
        self.assertGreater(snippet["start_line"], 1)
        self.assertTrue(snippet["text"].endswith("return 1"))
        self.assertLessEqual(len(snippet["text"]), 14000)

    def test_threshold_respects_explicit_manual_check(self):
        self.opinion["score"] = "80"
        self.assertFalse(self.review()["confidence"]["requires_human_review"])
        self.opinion["human_check"] = "Check line 3 against the caller's expected return type."
        self.assertTrue(self.review()["confidence"]["requires_human_review"])

    def test_changed_patch_opinion_cannot_be_used(self):
        run = Path(self.review()["path"])
        path = run / "patch_review.json"
        review = json.loads(path.read_bytes())
        review["score"] = 100
        path.write_text(json.dumps(review), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Patch review"):
            self.verify_positive(run)

    def test_resume_after_interruption_preserves_original_and_byte_offsets(self):
        self.failure = "propose_correction"
        with self.assertRaisesRegex(ModelError, "Review directory"):
            self.review()
        prior, = (self.workspace / "reviews").iterdir()
        self.failure = None
        self.requests.clear()
        self.replacement = "    # " + "x" * 620 + "\n    return 1"
        got = repair_review(self.workspace, prior, self.agents, top_k=0, finding_index=1)
        run = Path(got["path"])
        self.assertNotEqual(run, prior)
        self.assertEqual([n for n, _ in self.requests], ["propose_correction", "assess_patch"])
        context = self.requests[0][1]
        self.assertEqual(context["before"] + context["block"] + context["after"], self.original)
        self.assertEqual(context["shortlist"], [])
        self.assertEqual(context["historical_test_patterns"], [])
        expected = self.original.replace("    return 0", self.replacement.replace("\n", "\r\n"))
        self.assertEqual((run / "candidate" / self.source.name).read_bytes(), expected.encode())
        self.assertEqual(self.source.read_bytes(), self.original.encode())
        self.assertFalse((prior / "candidate.patch").exists())
        self.assertFalse((self.workspace / "experience.sqlite3").exists())

    def test_audit_only_then_refuse_wrong_finding_or_changed_source(self):
        got = self.review(audit_only=True)
        run = Path(got["path"])
        self.assertEqual(got["finding_indices"], [1])
        self.assertFalse((run / "repair_report.json").exists())
        with self.assertRaisesRegex(ValueError, "position"):
            repair_review(self.workspace, run, self.agents, finding_index=2)
        self.source.write_bytes(b"# updated")
        with self.assertRaisesRegex(ValueError, "source changed"):
            repair_review(self.workspace, run, self.agents)
        self.assertEqual(len(self.requests), 2)

    def test_refuse_invalid_and_overlong_replacements_without_staging(self):
        for replacement in ("    return 0", "    return (", "\x60\x60\x60python\nreturn 1",
                            "    # comment\n" * 25, "    return \x00"):
            with self.subTest(replacement=replacement):
                self.replacement = replacement
                got = self.review()
                self.assertEqual(got["repair_status"], "needs_review")
                self.assertFalse((Path(got["path"]) / "candidate.patch").exists())

    def test_revise_carries_failures_and_rejects_nonconsecutive_repeats(self):
        before = self.root / "before.xml"
        after = self.root / "after.xml"
        suite = '<testsuite><testcase name="target">{}</testcase><testcase name="control"/></testsuite>'
        before.write_text(suite.format("<failure/>"), encoding="utf-8")
        after.write_text(suite.format('<failure message="value out of range"/>'), encoding="utf-8")
        got = self.review()
        for value in (2, 1):
            run = Path(got["path"])
            candidate = run / "candidate" / self.source.name
            verified = verify_review(self.workspace, run, candidate, before, after, "target")
            self.assertFalse(verified["archived"])
            self.assertEqual(verified["confidence"]["score"], 91)
            self.assertEqual(verified["human_review"]["state"], "blocked")
            self.replacement = f"    return {value}"
            got = revise_review(self.workspace, run, self.agents)
        self.assertEqual(got["repair_status"], "needs_review")
        feedback = self.requests[-1][1]["previous_attempt"]
        self.assertNotIn("detection_memory", json.dumps(self.requests[-1][1]))
        self.assertEqual(self.requests[-1][1]["shortlist"], [])
        self.assertEqual(feedback["candidate_failures"][0]["message"], "value out of range")
        self.assertEqual(feedback["target_test"], "target")
        self.assertNotIn("rejected_candidates", feedback)
        self.assertIn("repeats", got["reason"])

    def test_stale_patch_stops_retry_before_contacting_the_model(self):
        run = Path(self.review()["path"])
        before = self.root / "before.xml"
        before.write_text('<testsuite><testcase name="target"><failure/></testcase>'
                          '<testcase name="control"/></testsuite>', encoding="utf-8")
        verify_review(self.workspace, run, run / "candidate" / self.source.name, before, before, "target")
        (run / "candidate.patch").write_bytes(b"changed")
        self.requests.clear()
        with self.assertRaisesRegex(ValueError, "patch changed"):
            revise_review(self.workspace, run, self.agents)
        self.assertEqual(self.requests, [])

    def test_skip_wide_finding_by_default_and_allow_explicit_selection(self):
        wide = {"status": "potential_deviation", "first_line": "1", "last_line": "20"}
        local = {**wide, "first_line": "19"}
        self.assertEqual(select_finding([wide, local]), 2)
        self.assertEqual(select_finding([wide, local], 1), 1)
        self.assertIsNone(select_finding([{"status": "insufficient_evidence"}]))
